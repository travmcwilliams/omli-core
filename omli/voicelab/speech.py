"""Find spoken regions with ffmpeg silencedetect.

This is WHERE they spoke, not WHAT they said. ASR is a separate, optional step.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

_SILENCE_START = re.compile(r"silence_start:\s*([-\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*([-\d.]+)")


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NO_WINDOW,
        text=True, errors="replace",
    )


def probe_duration(path: Path) -> float:
    cp = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ], timeout=30)
    try:
        return float(cp.stdout.strip())
    except ValueError:
        return 0.0


def has_audio(path: Path) -> bool:
    cp = _run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
    ], timeout=30)
    return "audio" in (cp.stdout or "").lower()


def parse_silencedetect(stderr: str, duration: float) -> list[tuple[float, float]]:
    """Turn silencedetect log lines into (silence_start, silence_end) pairs.

    Walk the log in order. A file that is all speech emits nothing. Silence
    that starts at 0 may still emit a start; silence that has no end runs to
    duration. An end with no start (file opened already silent) starts at 0.
    """
    events: list[tuple[str, float]] = []
    for line in stderr.splitlines():
        m = _SILENCE_START.search(line)
        if m:
            events.append(("start", float(m.group(1))))
            continue
        m = _SILENCE_END.search(line)
        if m:
            events.append(("end", float(m.group(1))))
    pairs: list[tuple[float, float]] = []
    open_at: float | None = None
    for kind, t in events:
        if kind == "start":
            open_at = t
        else:
            pairs.append((0.0 if open_at is None else open_at, t))
            open_at = None
    if open_at is not None:
        pairs.append((open_at, duration))
    return [(max(0.0, a), min(duration, b)) for a, b in pairs if b - a > 1e-3]


def speech_from_silences(
    silences: list[tuple[float, float]],
    duration: float,
    min_speech_s: float,
) -> list[dict[str, Any]]:
    """Invert silence into speech bands, dropping anything shorter than min_speech_s."""
    bands: list[dict[str, Any]] = []
    t = 0.0
    for a, b in sorted(silences):
        if a > t + min_speech_s:
            bands.append({"start": round(t, 3), "end": round(a, 3)})
        t = max(t, b)
    if duration > t + min_speech_s:
        bands.append({"start": round(t, 3), "end": round(duration, 3)})
    return bands


def detect_speech(
    path: Path,
    *,
    noise_db: float = -32.0,
    min_silence_s: float = 0.30,
    min_speech_s: float = 0.40,
) -> dict[str, Any]:
    """Run silencedetect. Returns {has_audio, duration, bands}."""
    rec: dict[str, Any] = {
        "path": str(path),
        "has_audio": False,
        "duration": 0.0,
        "bands": [],
    }
    if not path.is_file():
        rec["error"] = "missing"
        return rec
    rec["duration"] = probe_duration(path)
    rec["has_audio"] = has_audio(path)
    if not rec["has_audio"] or rec["duration"] <= 0:
        return rec
    filt = f"silencedetect=noise={noise_db}dB:d={min_silence_s}"
    cp = _run(["ffmpeg", "-v", "info", "-i", str(path), "-af", filt, "-f", "null", "-"])
    silences = parse_silencedetect(cp.stderr, rec["duration"])
    rec["bands"] = speech_from_silences(silences, rec["duration"], min_speech_s)
    return rec
