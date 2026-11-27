"""Mix the project's audio to one file, then mux it onto the picture.

Audio is rendered **once, independent of the video lane**. That is deliberate:
the two video lanes already risk diverging (risk r2), and giving audio its own
single path means a project sounds identical whether the picture went through
ffmpeg or the compositor. It also means audio work is testable by inspecting a
filtergraph rather than by rendering video.

The chain, per track, in this order:

    clip trim -> speed -> per-clip gain -> place on the timeline
      -> track gain/pan -> EQ -> compressor -> ducking
        -> mix -> master limiter -> loudness

Ducking is a sidechain compressor keyed off another track, which is why it has
to happen after that track exists in the graph but before the final mix.

Loudness targets -14 LUFS and the limiter ceiling is -1.5 dBFS. Both numbers
are measured rather than chosen: source loudness across the current library
spans 28.9 dB, and a -1.0 ceiling measured +0.2 dBFS off the encoded file
because AAC reconstructs a waveform that overshoots the PCM peak it was handed.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from omli.editlab import keyframes as kf
from omli.editlab.document import AudioTrack, Clip, Project

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

TARGET_LUFS = -14.0
PEAK_CEILING_DBFS = -1.5
SAMPLE_RATE = 48000

#: ffmpeg's atempo accepts 0.5-2.0 only. Outside that range it must be applied
#: as a product of stages, and getting it wrong is silent: the audio simply
#: does not change speed and drifts against the picture.
ATEMPO_LO, ATEMPO_HI = 0.5, 2.0

#: The track processors this module implements, in one place so a caller can
#: check a chain BEFORE a render rather than discovering it minutes in. The
#: dispatch below and this tuple must agree; test_editlab_mix asserts they do.
PROCESSORS = ("eq", "compressor", "gain")

#: Sources that cannot contribute audio, because they are single frames.
#:
#: WITHOUT THIS, A STILL SILENCES THE WHOLE FILM. `contributing` takes any clip
#: carrying a source path, and `track_for` puts an unnamed clip on the FIRST
#: audio track — so a project built from photographs fed eleven PNGs into the
#: mix, ffmpeg found no audio stream in the first of them, and the entire
#: filtergraph failed. The render still succeeded, reported "audio: silent",
#: and left a picture-only file: a total loss that announces itself as a
#: property rather than as an error.
#:
#: Found 2026-08-23 rendering the first audio-reactive stills piece.
STILL_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")


class AudioError(RuntimeError):
    pass


def ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise AudioError("ffmpeg is not on PATH")
    return found


def atempo_chain(speed: float) -> list[str]:
    """Speed as a product of in-range atempo stages."""
    if not speed or speed == 1.0 or speed <= 0:
        return []
    stages: list[float] = []
    remaining = float(speed)
    while remaining > ATEMPO_HI:
        stages.append(ATEMPO_HI)
        remaining /= ATEMPO_HI
    while remaining < ATEMPO_LO:
        stages.append(ATEMPO_LO)
        remaining /= ATEMPO_LO
    stages.append(remaining)
    return [f"atempo={s:.6f}" for s in stages]


def peak_ceiling_linear(dbfs: float = PEAK_CEILING_DBFS) -> float:
    return round(10 ** (dbfs / 20.0), 4)


def limiter(ceiling_dbfs: float = PEAK_CEILING_DBFS) -> str:
    """A true-peak limiter that actually limits.

    ``level=disabled`` is load-bearing: alimiter auto-levels by DEFAULT, which
    normalises the output back up and quietly undoes the ceiling it was just
    asked to enforce.
    """
    return f"alimiter=limit={peak_ceiling_linear(ceiling_dbfs)}:level=disabled"


def gain_filter(gain_db: Any, t0: float = 0.0) -> str:
    g = float(kf.value_at(gain_db, t0) or 0.0)
    return f"volume={g:.3f}dB" if abs(g) > 1e-3 else ""


def pan_filter(pan: Any, t0: float = 0.0) -> str:
    """-1 hard left, +1 hard right. Constant-power, so a centred pan is not
    quieter than a hard one - a linear pan law audibly dips in the middle."""
    p = max(-1.0, min(1.0, float(kf.value_at(pan, t0) or 0.0)))
    if abs(p) < 1e-3:
        return ""
    import math
    ang = (p + 1.0) * math.pi / 4.0          # 0..pi/2
    l, r = math.cos(ang), math.sin(ang)
    return f"pan=stereo|c0={l:.4f}*c0|c1={r:.4f}*c1"


def eq_filters(bands: Any) -> list[str]:
    """Peaking EQ bands: [{f, g, q}, ...]."""
    out = []
    for b in bands or []:
        f = float(b.get("f", 1000))
        g = float(b.get("g", 0))
        q = float(b.get("q", 1.0))
        if abs(g) < 1e-3:
            continue
        out.append(f"equalizer=f={f:.1f}:t=q:w={q:.3f}:g={g:.2f}")
    return out


def compressor_filter(p: Mapping[str, Any]) -> str:
    thr = float(p.get("threshold_db", -18.0))
    ratio = max(1.0, float(p.get("ratio", 3.0)))
    attack = max(0.01, float(p.get("attack_ms", 20.0)))
    release = max(0.01, float(p.get("release_ms", 250.0)))
    makeup = float(p.get("makeup_db", 0.0))
    # acompressor wants a linear threshold
    thr_lin = 10 ** (thr / 20.0)
    s = (f"acompressor=threshold={thr_lin:.6f}:ratio={ratio:.2f}"
         f":attack={attack:.2f}:release={release:.2f}")
    if abs(makeup) > 1e-3:
        s += f",volume={makeup:.2f}dB"
    return s


def duck_filter(depth_db: float, attack_s: float, release_s: float) -> str:
    """Sidechain compression: the key input pushes this track down."""
    thr_lin = 10 ** (-30.0 / 20.0)
    ratio = max(1.5, min(20.0, 10 ** (abs(depth_db) / 20.0)))
    return (f"sidechaincompress=threshold={thr_lin:.6f}:ratio={ratio:.2f}"
            f":attack={max(1.0, attack_s * 1000):.1f}"
            f":release={max(1.0, release_s * 1000):.1f}")


@dataclass
class AudioPlan:
    """The filtergraph plus the inputs it refers to. Buildable without ffmpeg."""
    inputs: list[tuple[str, Clip]] = field(default_factory=list)
    graph: str = ""
    out_label: str = "aout"
    tracks: list[str] = field(default_factory=list)
    silent: bool = True


def contributing(proj: Project, library: Mapping[str, Any]) -> list[Clip]:
    """Clips whose source audio should reach the mix."""
    order = {l.id: l for l in proj.layers}
    out = []
    for c in proj.clips:
        lay = order.get(c.layer)
        if lay is not None and lay.muted:
            continue
        src = library.get(c.clip_id)
        path = getattr(src, "path", "") or c.source
        if not path:
            continue
        if str(path).lower().endswith(STILL_SUFFIXES):
            continue
        out.append(c)
    return out


def track_for(clip: Clip, proj: Project) -> str:
    """Which audio track a clip feeds. Falls back to the first audio track."""
    named = getattr(clip, "audio_track", "") or ""
    ids = [a.id for a in proj.audio]
    if named and named in ids:
        return named
    return ids[0] if ids else ""


def build_plan(proj: Project, library: Mapping[str, Any], *,
               target_lufs: float | None = TARGET_LUFS,
               ceiling_dbfs: float = PEAK_CEILING_DBFS) -> AudioPlan:
    """Compile the whole audio side into one filtergraph.

    Pure enough to test: it names inputs and returns a string, and never runs
    anything.
    """
    plan = AudioPlan()
    clips = contributing(proj, library)
    if not clips:
        return plan

    tracks = proj.audio or [AudioTrack(id="MIX", name="Mix")]
    by_track: dict[str, list[str]] = {t.id: [] for t in tracks}

    parts: list[str] = []
    for i, c in enumerate(clips):
        src = library.get(c.clip_id)
        path = str(getattr(src, "path", "") or c.source)
        plan.inputs.append((path, c))

        chain = [f"atrim=start={float(c.src_in):.3f}"
                 f":duration={max(0.001, c.src_span):.3f}",
                 "asetpts=PTS-STARTPTS",
                 f"aresample={SAMPLE_RATE}"]
        chain += atempo_chain(c.speed)
        g = gain_filter(getattr(c, "gain_db", 0.0), float(c.t0))
        if g:
            chain.append(g)
        # a clip's fade-in doubles as its transition, so picture and sound
        # cross at the same instant rather than the audio popping in
        if c.transition_s > 0:
            chain.append(f"afade=t=in:st=0:d={float(c.transition_s):.3f}")
        delay_ms = int(round(float(c.t0) * 1000))
        if delay_ms > 0:
            chain.append(f"adelay={delay_ms}|{delay_ms}")
        label = f"c{i}"
        parts.append(f"[{i}:a]" + ",".join(chain) + f"[{label}]")

        tid = track_for(c, proj) or tracks[0].id
        by_track.setdefault(tid, []).append(label)

    # per-track: merge its clips, then its own processing chain
    live_tracks: list[str] = []
    for t in tracks:
        labels = by_track.get(t.id) or []
        if not labels or t.muted:
            continue
        tl = f"t_{t.id}"
        if len(labels) == 1:
            parts.append(f"[{labels[0]}]anull[{tl}]")
        else:
            parts.append("".join(f"[{l}]" for l in labels)
                         + f"amix=inputs={len(labels)}:normalize=0[{tl}]")
        chain = []
        g = gain_filter(t.gain_db)
        if g:
            chain.append(g)
        p = pan_filter(t.pan)
        if p:
            chain.append(p)
        for step in t.chain or []:
            name = str(step.get("name") or "")
            sp = step.get("params") or {}
            if name == "eq":
                chain += eq_filters(sp.get("bands"))
            elif name == "compressor":
                chain.append(compressor_filter(sp))
            elif name == "gain":
                chain.append(f"volume={float(sp.get('db', 0.0)):.2f}dB")
            else:
                raise AudioError(
                    f"track {t.id}: unknown processor {name!r} - "
                    f"known: {', '.join(PROCESSORS)}")
        if chain:
            parts.append(f"[{tl}]" + ",".join(chain) + f"[{tl}p]")
            tl = f"{tl}p"
        live_tracks.append(tl)
        by_track[t.id] = [tl]

    if not live_tracks:
        return plan

    # ducking, after every track exists so a key can reference one
    keyed: dict[str, str] = {}
    for t in tracks:
        if not t.duck_under:
            continue
        me = (by_track.get(t.id) or [None])[0]
        key = (by_track.get(t.duck_under) or [None])[0]
        if not me or not key:
            continue
        master = proj.master or {}
        depth = float(master.get("duck_depth_db", -9.0))
        attack = float(master.get("duck_attack_s", 0.15))
        release = float(master.get("duck_release_s", 0.5))
        # the key is consumed, so it is split first and one copy kept for the mix
        parts.append(f"[{key}]asplit=2[{key}k][{key}m]")
        parts.append(f"[{me}][{key}k]{duck_filter(depth, attack, release)}[{me}d]")
        keyed[t.id] = f"{me}d"
        keyed[t.duck_under] = f"{key}m"

    final = [keyed.get(t.id, (by_track.get(t.id) or [None])[0])
             for t in tracks if (by_track.get(t.id) or [None])[0]]
    final = [f for f in final if f]

    if len(final) == 1:
        parts.append(f"[{final[0]}]anull[mix]")
    else:
        parts.append("".join(f"[{f}]" for f in final)
                     + f"amix=inputs={len(final)}:normalize=0[mix]")

    master_chain = []
    if target_lufs is not None:
        master_chain.append(f"loudnorm=I={float(target_lufs):.1f}"
                            f":TP={ceiling_dbfs:.1f}:LRA=11")
    master_chain.append(limiter(ceiling_dbfs))
    parts.append(f"[mix]" + ",".join(master_chain) + f"[{plan.out_label}]")

    plan.graph = ";".join(parts)
    plan.tracks = [t.id for t in tracks]
    plan.silent = False
    return plan


def render_mix(proj: Project, library: Mapping[str, Any], out_wav: Path, *,
               target_lufs: float | None = TARGET_LUFS,
               ceiling_dbfs: float = PEAK_CEILING_DBFS,
               timeout: int = 1800) -> bool:
    """Render the audio mix. False when the project has no audio at all."""
    plan = build_plan(proj, library, target_lufs=target_lufs,
                      ceiling_dbfs=ceiling_dbfs)
    if plan.silent:
        return False

    cmd = [ffmpeg_bin(), "-y", "-v", "error"]
    for path, _ in plan.inputs:
        cmd += ["-i", str(path)]
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd += ["-filter_complex", plan.graph, "-map", f"[{plan.out_label}]",
            "-t", f"{proj.duration:.3f}",
            "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "2",
            str(out_wav)]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, creationflags=NO_WINDOW)
    if proc.returncode != 0:
        raise AudioError(
            (proc.stderr or b"").decode("utf-8", "replace").strip()[:500])
    return out_wav.exists() and out_wav.stat().st_size > 44


def mux(video: Path, audio: Path, out: Path, timeout: int = 1800) -> None:
    """Put the mix onto the picture without re-encoding the video."""
    proc = subprocess.run(
        [ffmpeg_bin(), "-y", "-v", "error", "-i", str(video), "-i", str(audio),
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
         "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        creationflags=NO_WINDOW)
    if proc.returncode != 0:
        raise AudioError(
            (proc.stderr or b"").decode("utf-8", "replace").strip()[:500])
