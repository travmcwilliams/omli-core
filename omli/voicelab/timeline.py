"""Map per-source speech bands onto a stitch-short's timeline."""
from __future__ import annotations

from typing import Any, Callable, Mapping


def stitch_timeline(
    clips: list[str],
    durations: Mapping[str, float],
    fade_s: float,
) -> list[dict[str, Any]]:
    """Each source clip's placement on the output timeline.

    shorts.py dissolves 0.18s at each join, so clip i starts at
    sum(dur[0:i]) - i*fade. A missing duration is skipped.
    """
    out: list[dict[str, Any]] = []
    t = 0.0
    for i, asset in enumerate(clips):
        dur = float(durations.get(asset) or 0.0)
        if dur <= 0:
            continue
        out.append({
            "asset": asset,
            "index": i,
            "t0": round(t, 3),
            "t1": round(t + dur, 3),
            "duration": round(dur, 3),
        })
        t += dur
        if i < len(clips) - 1:
            t -= fade_s
            if t < 0:
                t = 0.0
    return out


def map_bands(
    timeline: list[dict[str, Any]],
    per_clip: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Lift each clip-local speech band onto the output clock."""
    lines: list[dict[str, Any]] = []
    n = 0
    for slot in timeline:
        for band in per_clip.get(slot["asset"]) or []:
            local_s = float(band.get("start") or 0.0)
            local_e = float(band.get("end") or 0.0)
            n += 1
            lines.append({
                "id": n,
                "asset": slot["asset"],
                "t0": round(slot["t0"] + local_s, 3),
                "t1": round(slot["t0"] + local_e, 3),
                "text": str(band.get("text") or ""),
                "source": "detected",
            })
    return lines


def scan_movie(
    clips: list[str],
    durations: Mapping[str, float],
    fade_s: float,
    detect: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """detect(asset) -> detect_speech result for that source file."""
    timeline = stitch_timeline(clips, durations, fade_s)
    per_clip: dict[str, list[dict[str, Any]]] = {}
    audio_clips = 0
    for slot in timeline:
        rec = detect(slot["asset"])
        if rec.get("has_audio"):
            audio_clips += 1
        per_clip[slot["asset"]] = list(rec.get("bands") or [])
    lines = map_bands(timeline, per_clip)
    return {
        "timeline": timeline,
        "lines": lines,
        "audio_clips": audio_clips,
        "source_clips": len(timeline),
    }
