"""Look inside a clip: where it cuts, where it is black, how loud it is.

``draft`` without this is guessing. It takes a head trim and a shot length off
the pack and slices a window out of every clip, which lands wherever it lands -
mid-sentence, on a channel bumper, on a black frame between two plays. The
point of analysis is to replace that guess with the clip's own structure.

Three measurements, each answering a question the storyboard has to answer:

``scenes``    where does the picture cut? A compilation is dozens of separate
              plays; the cut list is the list of plays.
``black``     which stretches are black or near-black? Those are transitions
              and bumpers, never a shot worth keeping.
``audio``     integrated loudness and where the silence is. A reel assembled
              from clips at wildly different levels needs to know that before
              the render, not after.

Everything shells out to ffmpeg and is therefore slow - roughly real-time
divided by the decode speed. Scene detection decodes at reduced resolution on
purpose: a cut is a whole-frame change and survives a 320px downscale intact,
which buys most of the speed back.

Results are cached in a sidecar keyed by clip id, because this is expensive and
the answer does not change unless the file does.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from omli.reellab.render import NO_WINDOW, ffmpeg_bin, ffprobe_bin

log = logging.getLogger("omli.reellab.analyze")

#: A scene score is 0..1 whole-frame difference. 0.3 catches hard cuts without
#: firing on a fast camera pan; below ~0.2 every pan becomes a "cut".
DEFAULT_SCENE_THRESHOLD = 0.30

#: Height to decode at for scene detection. A cut survives the downscale; the
#: decode is several times cheaper.
SCENE_DECODE_WIDTH = 320

_SCENE_RE = re.compile(r"pts_time:([0-9.]+)")
_BLACK_RE = re.compile(r"black_start:([0-9.]+)\s+black_end:([0-9.]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)")
_LUFS_RE = re.compile(r"I:\s*(-?[0-9.]+)\s*LUFS")
_PEAK_RE = re.compile(r"Peak:\s*(-?[0-9.]+)\s*dBFS")


@dataclass
class ClipAnalysis:
    clip_id: str
    path: str = ""
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    bitrate_kbps: int | None = None
    has_audio: bool = False

    #: every raw detection, before strobe runs are collapsed
    scenes: list[float] = field(default_factory=list)
    #: spans where the picture strobed - effects, not cuts
    bursts: list[list[float]] = field(default_factory=list)
    #: (start, end) pairs of black
    black: list[list[float]] = field(default_factory=list)
    #: (start, end) pairs of silence
    silence: list[list[float]] = field(default_factory=list)

    loudness_lufs: float | None = None
    peak_dbfs: float | None = None

    # --- derived -----------------------------------------------------------
    shot_count: int = 0
    median_shot_s: float | None = None
    shortest_shot_s: float | None = None
    longest_shot_s: float | None = None
    black_s: float = 0.0
    silence_s: float = 0.0
    #: raw detections vs. what survives collapsing. A big gap between them
    #: means the clip is heavily effected, which is a fact about the source.
    raw_scene_count: int = 0
    effects_s: float = 0.0

    analyzed_at: str = ""
    elapsed_s: float = 0.0
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def _run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, creationflags=NO_WINDOW, text=True, errors="replace",
    )


def probe(path: Path) -> dict[str, Any]:
    """Container facts. Cheap - reads headers, does not decode."""
    proc = _run([
        ffprobe_bin(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ], timeout=120)
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    out: dict[str, Any] = {}
    fmt = data.get("format") or {}
    try:
        out["duration_s"] = float(fmt.get("duration"))
    except (TypeError, ValueError):
        out["duration_s"] = None
    try:
        out["bitrate_kbps"] = int(int(fmt.get("bit_rate")) / 1000)
    except (TypeError, ValueError):
        out["bitrate_kbps"] = None

    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "video" and "width" not in out:
            out["width"] = stream.get("width")
            out["height"] = stream.get("height")
            rate = str(stream.get("avg_frame_rate") or "0/0")
            try:
                num, den = rate.split("/")
                out["fps"] = round(float(num) / float(den), 3) if float(den) else None
            except (ValueError, ZeroDivisionError):
                out["fps"] = None
        elif stream.get("codec_type") == "audio":
            out["has_audio"] = True
    out.setdefault("has_audio", False)
    return out


def detect_scenes(path: Path, threshold: float = DEFAULT_SCENE_THRESHOLD,
                  timeout: int = 1800) -> list[float]:
    """Timestamps where the picture cuts.

    ``select`` emits only the frames that scored above the threshold, and
    ``showinfo`` prints their timestamps to stderr. Output goes to null - we
    want the log, not the frames.
    """
    proc = _run([
        ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path),
        "-vf", f"scale={SCENE_DECODE_WIDTH}:-2,select='gt(scene,{threshold})',showinfo",
        "-an", "-f", "null", "-",
    ], timeout=timeout)
    return [round(float(m), 3) for m in _SCENE_RE.findall(proc.stderr or "")]


def detect_black(path: Path, min_s: float = 0.1, timeout: int = 1800) -> list[list[float]]:
    proc = _run([
        ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path),
        "-vf", f"scale={SCENE_DECODE_WIDTH}:-2,blackdetect=d={min_s}:pic_th=0.98",
        "-an", "-f", "null", "-",
    ], timeout=timeout)
    return [[round(float(a), 3), round(float(b), 3)]
            for a, b in _BLACK_RE.findall(proc.stderr or "")]


def measure_audio(path: Path, timeout: int = 1800) -> dict[str, Any]:
    """Integrated loudness, true peak, and where the silence is.

    ``ebur128`` reports programme loudness the way a platform measures it, so
    matching clips to each other means matching this number - not peak, which
    a single stray transient can dominate.
    """
    proc = _run([
        ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path),
        "-af", "ebur128=peak=true,silencedetect=noise=-40dB:d=0.5",
        "-vn", "-f", "null", "-",
    ], timeout=timeout)
    err = proc.stderr or ""
    lufs = _LUFS_RE.findall(err)
    peak = _PEAK_RE.findall(err)
    starts = [float(x) for x in _SILENCE_START_RE.findall(err)]
    ends = [float(x) for x in _SILENCE_END_RE.findall(err)]
    silence = [[round(s, 3), round(e, 3)] for s, e in zip(starts, ends)]
    return {
        "loudness_lufs": float(lufs[-1]) if lufs else None,
        "peak_dbfs": float(peak[-1]) if peak else None,
        "silence": silence,
    }


#: Detections closer together than this are one event, not separate cuts.
#: 0.25s is comfortably longer than any flash and far shorter than any shot
#: worth keeping.
BURST_GAP_S = 0.25


def collapse_bursts(scenes: Iterable[float],
                    min_gap: float = BURST_GAP_S) -> tuple[list[float], list[list[float]]]:
    """Separate real cuts from strobe runs.

    Measured on this library: a flash/shake sequence makes the detector fire on
    *every frame* - runs of up to 76 consecutive detections 0.04s apart. Counted
    naively that reads as 2,242 shots in an 8-minute clip, and the median "shot"
    comes out at two frames. It is one effect, not two thousand cuts.

    Returns ``(boundaries, bursts)`` - one boundary per event, plus the spans
    where the picture was strobing. Those spans are the opposite of a good shot
    candidate, so they are reported rather than thrown away.
    """
    marks = sorted(set(float(s) for s in scenes))
    if not marks:
        return [], []
    boundaries: list[float] = [marks[0]]
    bursts: list[list[float]] = []
    run_start = marks[0]
    run_len = 1
    for prev, cur in zip(marks, marks[1:]):
        if cur - prev < min_gap:
            run_len += 1
            continue
        if run_len >= 3:
            bursts.append([round(run_start, 3), round(prev, 3)])
        boundaries.append(cur)
        run_start = cur
        run_len = 1
    if run_len >= 3:
        bursts.append([round(run_start, 3), round(marks[-1], 3)])
    return boundaries, bursts


def shot_lengths(scenes: Iterable[float], duration: float | None,
                 collapse: bool = True) -> list[float]:
    """Gaps between cuts - i.e. how long each shot runs.

    Strobe runs collapse to one boundary by default; without that the statistic
    describes the effects, not the edit.
    """
    marks = sorted(set(float(s) for s in scenes))
    if collapse:
        marks, _ = collapse_bursts(marks)
    if duration:
        marks = [m for m in marks if 0 < m < duration]
    bounds = [0.0] + marks + ([float(duration)] if duration else [])
    return [round(b - a, 3) for a, b in zip(bounds, bounds[1:]) if b > a]


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    return round(s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2, 3)


def analyze_clip(clip_id: str, path: Path, *,
                 scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
                 with_audio: bool = True) -> ClipAnalysis:
    from datetime import datetime, timezone

    started = time.time()
    rec = ClipAnalysis(clip_id=clip_id, path=str(path),
                       analyzed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if not path.exists():
        rec.errors.append("file missing")
        return rec

    try:
        facts = probe(path)
    except Exception as exc:  # noqa: BLE001
        rec.errors.append(f"probe: {exc}")
        facts = {}
    for key in ("duration_s", "width", "height", "fps", "bitrate_kbps", "has_audio"):
        if key in facts:
            setattr(rec, key, facts[key])

    try:
        rec.scenes = detect_scenes(path, scene_threshold)
    except Exception as exc:  # noqa: BLE001
        rec.errors.append(f"scenes: {exc}")
    try:
        rec.black = detect_black(path)
    except Exception as exc:  # noqa: BLE001
        rec.errors.append(f"black: {exc}")

    if with_audio and rec.has_audio:
        try:
            audio = measure_audio(path)
            rec.loudness_lufs = audio["loudness_lufs"]
            rec.peak_dbfs = audio["peak_dbfs"]
            rec.silence = audio["silence"]
        except Exception as exc:  # noqa: BLE001
            rec.errors.append(f"audio: {exc}")

    rec.raw_scene_count = len(rec.scenes)
    _, rec.bursts = collapse_bursts(rec.scenes)
    rec.effects_s = round(sum(b - a for a, b in rec.bursts), 3)
    lengths = shot_lengths(rec.scenes, rec.duration_s)
    rec.shot_count = len(lengths)
    rec.median_shot_s = _median(lengths)
    rec.shortest_shot_s = round(min(lengths), 3) if lengths else None
    rec.longest_shot_s = round(max(lengths), 3) if lengths else None
    rec.black_s = round(sum(b - a for a, b in rec.black), 3)
    rec.silence_s = round(sum(b - a for a, b in rec.silence), 3)
    rec.elapsed_s = round(time.time() - started, 1)
    return rec


# --------------------------------------------------------------------------
# picking shots from the analysis - the reason it exists
# --------------------------------------------------------------------------

def usable_segments(rec: ClipAnalysis, *, min_s: float = 2.0,
                    head_skip_s: float = 0.0) -> list[list[float]]:
    """Scene-bounded stretches that are neither black nor too short.

    These are the candidate shots. A segment is trimmed inward off each cut by
    a few frames - a scene boundary lands ON the cut, and starting exactly
    there catches the last frame of the previous shot.
    """
    edge = 0.08
    collapsed, bursts = collapse_bursts(rec.scenes)
    marks = sorted(set([0.0] + collapsed
                       + ([float(rec.duration_s)] if rec.duration_s else [])))
    # a strobing stretch is the worst place to take a shot from, so it is
    # excluded on the same footing as black
    black = [(a, b) for a, b in rec.black] + [(a, b) for a, b in bursts]
    out: list[list[float]] = []
    for a, b in zip(marks, marks[1:]):
        start, end = a + edge, b - edge
        if start < head_skip_s:
            start = head_skip_s
        if end - start < min_s:
            continue
        # drop anything overlapping a black stretch
        if any(not (end <= ba or start >= bb) for ba, bb in black):
            continue
        out.append([round(start, 3), round(end, 3)])
    return out


def best_segments(rec: ClipAnalysis, *, count: int = 3, length_s: float = 4.0,
                  head_skip_s: float = 0.0) -> list[list[float]]:
    """The ``count`` longest usable segments, each capped to ``length_s``.

    Longest-first is a proxy, not taste: a long uninterrupted shot in a
    compilation is usually the play itself rather than a title card or a
    reaction cutaway.
    """
    segments = usable_segments(rec, min_s=min(2.0, length_s), head_skip_s=head_skip_s)
    segments.sort(key=lambda s: s[1] - s[0], reverse=True)
    picked = []
    for start, end in segments[:count]:
        picked.append([start, round(min(end, start + length_s), 3)])
    picked.sort()
    return picked


# --------------------------------------------------------------------------
# the sidecar
# --------------------------------------------------------------------------

def rederive(rec: ClipAnalysis) -> ClipAnalysis:
    """Recompute the derived fields from already-measured raw data.

    The expensive part is decoding; the cheap part is deciding what the
    detections mean. When that decision changes - a different burst gap, a
    different minimum shot - this replays it over the cache instead of
    re-decoding hours of video.
    """
    rec.raw_scene_count = len(rec.scenes)
    _, rec.bursts = collapse_bursts(rec.scenes)
    rec.effects_s = round(sum(b - a for a, b in rec.bursts), 3)
    lengths = shot_lengths(rec.scenes, rec.duration_s)
    rec.shot_count = len(lengths)
    rec.median_shot_s = _median(lengths)
    rec.shortest_shot_s = round(min(lengths), 3) if lengths else None
    rec.longest_shot_s = round(max(lengths), 3) if lengths else None
    rec.black_s = round(sum(b - a for a, b in rec.black), 3)
    rec.silence_s = round(sum(b - a for a, b in rec.silence), 3)
    return rec


def from_dict(data: dict) -> ClipAnalysis:
    fields = set(ClipAnalysis.__dataclass_fields__)
    return ClipAnalysis(**{k: v for k, v in data.items() if k in fields})


def load_analysis(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    out: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("clip_id"):
            out[rec["clip_id"]] = rec
    return out


def append_analysis(path: Path, rec: ClipAnalysis) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(rec.to_json() + "\n")
