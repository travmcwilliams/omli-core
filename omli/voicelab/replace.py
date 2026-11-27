"""Synthesise replacement lines (Kokoro) and mux them onto a silent picture."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from omli.voicelab.speech import probe_duration

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

#: tools/demo-reel/kokoro_synth.py — one model load for the whole script.
_SYNTH = Path(__file__).resolve().parents[2] / "tools" / "demo-reel" / "kokoro_synth.py"


def _run(cmd: list[str], timeout: int = 300, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, creationflags=NO_WINDOW, text=True, errors="replace",
    )


def line_cache_name(text: str, voice: str, speed: float) -> str:
    raw = f"{voice}|{speed:.3f}|{text.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16] + ".wav"


def synth_lines(
    lines: list[Mapping[str, Any]],
    out_dir: Path,
    *,
    voice: str,
    speed: float,
    lang_code: str,
    repo_id: str,
    python: str | None = None,
) -> dict[str, Any]:
    """Batch-synth every non-empty line. Cached by content hash."""
    out_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for line in lines:
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        wav = out_dir / line_cache_name(text, voice, speed)
        items.append({"path": str(wav), "text": text, "t0": float(line.get("t0") or 0.0)})
    if not items:
        return {"ok": True, "written": 0, "cached": 0, "items": []}
    if not _SYNTH.is_file():
        return {"ok": False, "error": f"kokoro_synth.py missing at {_SYNTH}", "items": []}
    job = {
        "voice": voice, "speed": speed, "lang_code": lang_code,
        "repo_id": repo_id, "items": [{"path": it["path"], "text": it["text"]} for it in items],
    }
    cp = _run(
        [python or sys.executable, str(_SYNTH)],
        timeout=600,
        stdin=json.dumps(job),
    )
    try:
        summary = json.loads(cp.stdout.strip().splitlines()[-1]) if cp.stdout.strip() else {}
    except json.JSONDecodeError:
        summary = {}
    if cp.returncode != 0 or summary.get("error"):
        return {
            "ok": False,
            "error": summary.get("error") or (cp.stderr or "kokoro failed")[:400],
            "items": [],
        }
    for it in items:
        it["duration"] = probe_duration(Path(it["path"]))
    return {
        "ok": True,
        "written": int(summary.get("written") or 0),
        "cached": int(summary.get("cached") or 0),
        "sample_rate": int(summary.get("sample_rate") or 24000),
        "items": items,
    }


def mix_voice(
    picture: Path,
    items: list[Mapping[str, Any]],
    out_path: Path,
) -> dict[str, Any]:
    """Place each wav at t0 on a silent bed and mux onto the picture.

    Same idea as tools/demo-reel/build.mjs: offsets live on the OUTPUT clock,
    so a line's start is derivable, not eyeballed. Picture may have no audio.
    """
    if not picture.is_file():
        return {"ok": False, "error": "picture missing"}
    live = [it for it in items if Path(str(it["path"])).is_file()]
    if not live:
        return {"ok": False, "error": "no synthesised lines"}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    inputs = ["-i", str(picture)]
    for it in live:
        inputs += ["-i", str(it["path"])]
    # adelay wants milliseconds; stereo pad so amix does not drop a channel.
    delayed = []
    for i, it in enumerate(live, start=1):
        ms = max(0, int(round(float(it.get("t0") or 0.0) * 1000)))
        delayed.append(f"[{i}:a]adelay={ms}|{ms},aformat=sample_fmts=fltp:channel_layouts=mono[a{i}]")
    mix_in = "".join(f"[a{i}]" for i in range(1, len(live) + 1))
    fc = ";".join(delayed) + f";{mix_in}amix=inputs={len(live)}:dropout_transition=0:normalize=0[aout]"
    tmp = out_path.with_suffix(".partial.mp4")
    cp = _run([
        "ffmpeg", "-v", "error", "-y", *inputs,
        "-filter_complex", fc,
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-shortest", "-movflags", "+faststart",
        "-f", "mp4", str(tmp),
    ], timeout=300)
    if cp.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink()
        return {"ok": False, "error": (cp.stderr or "mux failed")[:400]}
    tmp.replace(out_path)
    return {"ok": True, "file": str(out_path), "duration": probe_duration(out_path)}
