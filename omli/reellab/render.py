"""The only part that shells out. Turns an approved timeline into a file.

Two passes, deliberately:

1. every shot renders alone, to a normalised intermediate (same codec, size,
   fps and pixel format for all of them)
2. the intermediates join

Doing it that way costs one extra encode and buys three things: a failed shot
names itself instead of collapsing a 40-minute filter_complex, a re-render of
one changed shot reuses the rest, and the join can be a stream copy when there
are no transitions - which is near-instant regardless of reel length.

Joining is not one method but two, and the difference matters:

``concat demuxer``  hard cuts only, ``-c copy``, no re-encode. Requires every
                    input to be byte-compatible, which pass 1 guarantees.
``xfade``           crossfades, and it re-encodes the whole reel. Only used
                    when a shot actually asks for a transition.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from omli.reellab.looks import atempo_chain, build_filtergraph, resolve_format

log = logging.getLogger("omli.reellab.render")

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

#: Pass-1 intermediates. Chosen so the concat demuxer can stream-copy them.
INTERMEDIATE_VCODEC = ("-c:v", "libx264", "-preset", "veryfast", "-crf", "18")
INTERMEDIATE_ACODEC = ("-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2")

#: Where every shot's audio is normalised to. -14 LUFS is what the short-form
#: platforms normalise uploads to, so hitting it here means the platform's own
#: pass has nothing left to do and the reel sounds the same after upload.
DEFAULT_TARGET_LUFS = -14.0

#: True-peak ceiling, as ffmpeg's alimiter wants it (linear, not dB).
#: -1.5 dBFS = 10 ** (-1.5/20). The headroom is not superstition: AAC
#: reconstructs a waveform that overshoots the PCM peak it was handed, so a
#: limiter set at -1.0 measured +0.2 dBFS off the encoded file.
PEAK_CEILING_DBFS = -1.5
PEAK_CEILING_LINEAR = round(10 ** (PEAK_CEILING_DBFS / 20), 4)


class RenderError(RuntimeError):
    pass


@dataclass
class ShotResult:
    index: int
    clip_id: str
    path: str = ""
    seconds: float = 0.0
    ok: bool = False
    error: str = ""


@dataclass
class ReelResult:
    name: str
    output: str = ""
    seconds: float = 0.0
    bytes: int = 0
    shots: list[ShotResult] = field(default_factory=list)
    joined_by: str = ""
    elapsed_s: float = 0.0
    ok: bool = False
    error: str = ""


def ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise RenderError("ffmpeg is not on PATH")
    return found


def ffprobe_bin() -> str:
    found = shutil.which("ffprobe")
    if not found:
        raise RenderError("ffprobe is not on PATH")
    return found


def _run(cmd: Sequence[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, creationflags=NO_WINDOW, text=True, errors="replace",
    )


def probe_duration(path: Path) -> float | None:
    """Seconds, from the container. ``None`` when ffprobe cannot tell."""
    try:
        proc = _run([
            ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ], timeout=60)
    except (RenderError, subprocess.TimeoutExpired):
        return None
    raw = (proc.stdout or "").strip()
    try:
        d = float(raw)
    except ValueError:
        return None
    return d if d > 0 else None


def has_audio(path: Path) -> bool:
    """Whether the file carries an audio stream.

    A reel that mixes clips with and without audio desyncs on concat unless the
    silent ones get a generated silent track, so this drives that decision
    rather than being cosmetic.
    """
    try:
        proc = _run([
            ffprobe_bin(), "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0", str(path),
        ], timeout=60)
    except (RenderError, subprocess.TimeoutExpired):
        return False
    return bool((proc.stdout or "").strip())


def loudnorm_chain(target_lufs: float | None,
                   measured_lufs: float | None = None) -> list[str]:
    """Bring one shot to ``target_lufs``.

    Measured on this library, source loudness ran from -8.5 to -37.4 LUFS - a
    28.9 dB spread. Concatenated untouched, a reel lurches between shots.

    Two routes, and the difference is real:

    * with a ``measured_lufs`` from the analysis pass, apply the difference as
      a flat ``volume`` gain. One pass, no compression, and each clip keeps its
      own dynamics.
    * without one, fall back to single-pass ``loudnorm``, which has to guess at
      the programme loudness as it goes and therefore compresses.

    The gain route is preferred precisely because it does *not* touch dynamics:
    a highlight reel lives on its transients, and squashing them to hit a
    number costs more than the number is worth.
    """
    if target_lufs is None:
        return []
    if measured_lufs is not None:
        delta = float(target_lufs) - float(measured_lufs)
        if abs(delta) < 0.1:
            return []
        # a clip 25 dB down cannot be lifted 25 dB without lifting its noise
        # floor with it; cap the boost and report the shortfall by leaving it
        delta = max(-30.0, min(20.0, delta))
        # A gain alone clips. Loudness is an AVERAGE, so a clip well below
        # target on average can still peak near full scale, and lifting it to
        # hit the average drives those peaks past 0 dBFS. Measured: raising
        # one clip +5.1 dB took the finished reel to +3.5 dBFS. The limiter
        # catches exactly those transients and is why it is not optional.
        # level=disabled is load-bearing: alimiter auto-levels by DEFAULT,
        # which normalises the output back up and quietly undoes the ceiling
        # it was just asked to enforce.
        return [f"volume={delta:.2f}dB",
                f"alimiter=limit={PEAK_CEILING_LINEAR}:level=disabled"]
    return [f"loudnorm=I={float(target_lufs):.1f}:TP=-1.5:LRA=11"]


def _escape_drawtext(text: str) -> str:
    """ffmpeg's drawtext parser is fussy; these five characters break it."""
    out = text.replace("\\", "\\\\").replace(":", r"\:").replace("'", r"\'")
    return out.replace("%", r"\%").replace(",", r"\,")


#: drawtext resolves a font through fontconfig, which does not exist on
#: Windows - without an explicit file it fails the whole render with
#: "Cannot load default config file". First one present wins.
FONT_FALLBACKS = (
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/verdanab.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


def default_font() -> str:
    for candidate in FONT_FALLBACKS:
        if Path(candidate).exists():
            return candidate
    return ""


def caption_filter(text: str, style: Mapping[str, Any] | None = None) -> str:
    """A drawtext filter for a burned-in caption, or "" for no caption."""
    text = (text or "").strip()
    if not text:
        return ""
    style = dict(style or {})
    if not style.get("fontfile"):
        style["fontfile"] = default_font()
    parts = [
        f"text='{_escape_drawtext(text)}'",
        f"fontsize={style.get('fontsize', 54)}",
        f"fontcolor={style.get('fontcolor', 'white')}",
        f"box=1",
        f"boxcolor={style.get('boxcolor', 'black@0.45')}",
        f"boxborderw={style.get('boxborderw', 18)}",
        f"x={style.get('x', '(w-text_w)/2')}",
        f"y={style.get('y', 'h-text_h-140')}",
    ]
    font = style.get("fontfile")
    if font:
        # a Windows path inside a filter needs its colon and slashes escaped
        safe = str(font).replace("\\", "/").replace(":", r"\:")
        parts.insert(0, f"fontfile='{safe}'")
    return "drawtext=" + ":".join(parts)


def render_shot(
    src: Path,
    out: Path,
    *,
    in_s: float,
    out_s: float | None,
    look: str,
    fmt: str,
    speed: float = 1.0,
    caption: str = "",
    caption_style: Mapping[str, Any] | None = None,
    pack_looks: Mapping[str, Any] | None = None,
    pack_formats: Mapping[str, Any] | None = None,
    target_lufs: float | None = DEFAULT_TARGET_LUFS,
    measured_lufs: float | None = None,
    timeout: int = 900,
) -> ShotResult:
    """Cut, grade, fit and encode one shot to a normalised intermediate."""
    res = ShotResult(index=-1, clip_id=src.stem, path=str(out))
    if not src.exists():
        res.error = f"source missing: {src}"
        return res

    vf = build_filtergraph(look=look, fmt=fmt, speed=speed,
                           pack_looks=pack_looks, pack_formats=pack_formats)
    cap = caption_filter(caption, caption_style)
    if cap:
        # captions burn after the fit, so the size is the OUTPUT size and the
        # text does not get scaled with the picture
        vf = f"{vf},{cap}"

    spec = resolve_format(fmt, pack_formats)
    out.parent.mkdir(parents=True, exist_ok=True)

    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error"]
    # -ss before -i seeks fast (keyframe-accurate); the re-encode that follows
    # makes it frame-accurate anyway, so there is no reason to seek slowly
    if in_s:
        cmd += ["-ss", f"{float(in_s):.3f}"]
    if out_s is not None:
        cmd += ["-to", f"{float(out_s):.3f}"]
    cmd += ["-i", str(src), "-vf", vf]

    src_has_audio = has_audio(src)
    if src_has_audio:
        af = atempo_chain(speed)
        af += loudnorm_chain(target_lufs, measured_lufs)
        if af:
            cmd += ["-af", ",".join(af)]
        cmd += list(INTERMEDIATE_ACODEC)
    else:
        # generate silence so every intermediate has the same stream layout;
        # without this the concat demuxer drops audio from the whole reel
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-shortest", *INTERMEDIATE_ACODEC]

    cmd += [*INTERMEDIATE_VCODEC, "-r", str(int(spec["fps"])),
            "-video_track_timescale", "90000", str(out)]

    try:
        proc = _run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        res.error = f"ffmpeg timed out after {timeout}s"
        return res
    if proc.returncode != 0 or not out.exists():
        res.error = (proc.stderr or "ffmpeg failed").strip()[:400]
        return res

    res.ok = True
    res.seconds = probe_duration(out) or 0.0
    return res


def concat_copy(parts: Sequence[Path], out: Path, timeout: int = 1800) -> None:
    """Join by stream copy. Only valid for byte-compatible inputs."""
    listing = out.parent / f"{out.stem}.concat.txt"
    # the concat demuxer takes single quotes literally, so they are escaped
    listing.write_text(
        "\n".join(f"file '{str(p.resolve()).replace(chr(39), chr(39) * 3)}'" for p in parts) + "\n",
        encoding="utf-8",
    )
    proc = _run([
        ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(listing),
        "-c", "copy", str(out),
    ], timeout=timeout)
    listing.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RenderError((proc.stderr or "concat failed").strip()[:400])


def build_xfade_graph(durations: Sequence[float], transitions: Sequence[float]) -> str:
    """Chained ``xfade`` + ``acrossfade`` over N pre-rendered shots.

    ``xfade``'s ``offset`` is measured on the OUTPUT clock of everything so
    far, and each fade shortens that total by its own duration. Tracking the
    running total is the whole difficulty here - using the raw sum of input
    durations makes every fade after the first land late.
    """
    n = len(durations)
    if n < 2:
        raise RenderError("xfade needs at least two shots")

    v_prev, a_prev = "[0:v]", "[0:a]"
    parts: list[str] = []
    running = float(durations[0])
    for i in range(1, n):
        d = float(transitions[i]) if i < len(transitions) else 0.0
        d = max(0.01, d)
        offset = max(0.0, running - d)
        v_out = f"[v{i}]"
        a_out = f"[a{i}]"
        parts.append(
            f"{v_prev}[{i}:v]xfade=transition=fade:duration={d:.3f}:"
            f"offset={offset:.3f}{v_out}"
        )
        parts.append(f"{a_prev}[{i}:a]acrossfade=d={d:.3f}{a_out}")
        v_prev, a_prev = v_out, a_out
        running = offset + float(durations[i])
    return ";".join(parts) + f";{v_prev}format=yuv420p[vout]"


def concat_xfade(
    parts: Sequence[Path],
    durations: Sequence[float],
    transitions: Sequence[float],
    out: Path,
    fps: int = 30,
    timeout: int = 3600,
) -> None:
    graph = build_xfade_graph(durations, transitions)
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error"]
    for p in parts:
        cmd += ["-i", str(p)]
    a_label = f"[a{len(parts) - 1}]"
    cmd += ["-filter_complex", graph, "-map", "[vout]", "-map", a_label,
            *INTERMEDIATE_VCODEC, *INTERMEDIATE_ACODEC, "-r", str(fps), str(out)]
    proc = _run(cmd, timeout=timeout)
    if proc.returncode != 0:
        raise RenderError((proc.stderr or "xfade failed").strip()[:400])


def render_reel(
    timeline: Mapping[str, Any],
    library: Mapping[str, Any],
    out_path: Path,
    *,
    work_dir: Path,
    pack_looks: Mapping[str, Any] | None = None,
    pack_formats: Mapping[str, Any] | None = None,
    caption_style: Mapping[str, Any] | None = None,
    target_lufs: float | None = DEFAULT_TARGET_LUFS,
    loudness: Mapping[str, float] | None = None,
    keep_intermediates: bool = False,
) -> ReelResult:
    """Render an already-validated timeline. Validate first; this does not.

    ``loudness`` maps clip_id -> measured LUFS (from the analysis pass). Where
    a clip is present, its shot is levelled with a flat gain; where it is not,
    loudnorm estimates instead.
    """
    started = time.time()
    name = str(timeline.get("name") or out_path.stem)
    fmt = str(timeline.get("format") or "wide_720")
    result = ReelResult(name=name, output=str(out_path))

    slots = list(timeline.get("shots") or [])
    if not slots:
        result.error = "timeline has no shots"
        return result

    work_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []

    for slot in slots:
        clip = library.get(slot["clip_id"])
        if clip is None:
            sr = ShotResult(index=slot["index"], clip_id=slot["clip_id"],
                            error="not in library")
            result.shots.append(sr)
            result.error = f"shot {slot['index'] + 1}: not in library"
            return result

        part = work_dir / f"{name}-{slot['index']:03d}.mp4"
        sr = render_shot(
            Path(getattr(clip, "path", "")), part,
            in_s=slot.get("in_s") or 0.0,
            out_s=slot.get("out_s"),
            look=slot.get("look") or "",
            fmt=fmt,
            speed=slot.get("speed") or 1.0,
            caption=slot.get("caption") or "",
            caption_style=caption_style,
            pack_looks=pack_looks,
            pack_formats=pack_formats,
            target_lufs=target_lufs,
            measured_lufs=(loudness or {}).get(slot["clip_id"]),
        )
        sr.index = slot["index"]
        sr.clip_id = slot["clip_id"]
        result.shots.append(sr)
        if not sr.ok:
            result.error = f"shot {slot['index'] + 1} ({sr.clip_id}): {sr.error}"
            return result
        parts.append(part)

    transitions = [float(s.get("transition_s") or 0.0) for s in slots]
    durations = [s.seconds for s in result.shots]
    out_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        if len(parts) == 1:
            shutil.copyfile(parts[0], out_path)
            result.joined_by = "single shot"
        elif any(t > 0 for t in transitions[1:]):
            spec = resolve_format(fmt, pack_formats)
            concat_xfade(parts, durations, transitions, out_path, fps=int(spec["fps"]))
            result.joined_by = "xfade"
        else:
            concat_copy(parts, out_path)
            result.joined_by = "concat copy"
    except RenderError as exc:
        result.error = str(exc)
        return result

    if not keep_intermediates:
        for p in parts:
            p.unlink(missing_ok=True)

    result.ok = out_path.exists()
    result.bytes = out_path.stat().st_size if result.ok else 0
    result.seconds = probe_duration(out_path) or 0.0
    result.elapsed_s = round(time.time() - started, 1)
    return result


def append_ledger(path: Path, record: Mapping[str, Any]) -> None:
    """Append-only run ledger. Primitive 3: successors, never mutation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
