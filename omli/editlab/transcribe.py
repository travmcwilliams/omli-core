"""Word-level transcription, cached beside the media.

The expensive part is the model; the cheap part is turning words into caption
lines. So this caches the raw word list per clip and lets text.py re-group it
however the style wants - changing caption length or break rules costs nothing
after the first pass.

Fail closed, per OMLi convention: absent an ASR backend this raises with an
install hint rather than silently producing empty captions, because empty
captions look like "nothing was said" rather than "nothing was run".

The model is named by the pack, not here. Core knows there is *an* ASR
backend, not which one.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from omli.editlab.text import Word

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


class TranscribeError(RuntimeError):
    pass


def available() -> tuple[bool, str]:
    """(usable, why-not). Checked before anything expensive starts."""
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False, ("faster-whisper is not installed - "
                       "pip install faster-whisper (the editlab extra)")
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg is not on PATH"
    return True, ""


def cache_path(root: Path, clip_id: str, model: str) -> Path:
    return root / f"{clip_id}.{model}.words.json"


def load_cached(root: Path, clip_id: str, model: str) -> list[Word] | None:
    p = cache_path(root, clip_id, model)
    if not p.exists():
        return None
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return [Word(text=str(r["text"]), t0=float(r["t0"]), t1=float(r["t1"]))
            for r in rows.get("words", [])]


def save_cached(root: Path, clip_id: str, model: str, words: Sequence[Word],
                meta: Mapping[str, Any] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    p = cache_path(root, clip_id, model)
    p.write_text(json.dumps({
        "clip_id": clip_id, "model": model,
        **(dict(meta or {})),
        "words": [{"text": w.text, "t0": round(w.t0, 3), "t1": round(w.t1, 3)}
                  for w in words],
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def extract_audio(src: Path, out_wav: Path, *, start: float = 0.0,
                  duration: float | None = None) -> Path:
    """16 kHz mono - what every ASR model wants, and a fraction of the bytes."""
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav)]
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=NO_WINDOW)
    if proc.returncode != 0 or not out_wav.exists():
        raise TranscribeError(
            (proc.stderr or b"").decode("utf-8", "replace").strip()[:300])
    return out_wav


def transcribe(src: Path, *, model: str = "base", language: str = "",
               compute_type: str = "int8", work: Path | None = None
               ) -> tuple[list[Word], dict[str, Any]]:
    """Word-level transcription of one media file.

    ``int8`` is the default compute type because this machine has no usable
    CUDA provider - the GPU is present but torch is the CPU-only build.
    """
    ok, why = available()
    if not ok:
        raise TranscribeError(why)
    from faster_whisper import WhisperModel

    work = work or src.parent
    wav = extract_audio(src, work / f"_asr_{src.stem}.wav")
    started = time.time()
    try:
        m = WhisperModel(model, device="cpu", compute_type=compute_type)
        segments, info = m.transcribe(
            str(wav), word_timestamps=True,
            language=(language or None), vad_filter=True)
        words: list[Word] = []
        for seg in segments:
            for w in (seg.words or []):
                text = (w.word or "").strip()
                if text:
                    words.append(Word(text=text, t0=float(w.start),
                                      t1=float(w.end)))
    finally:
        wav.unlink(missing_ok=True)

    meta = {
        "model": model,
        "language": getattr(info, "language", "") if "info" in dir() else "",
        "elapsed_s": round(time.time() - started, 1),
        "words": len(words),
    }
    return words, meta


def for_clip(root: Path, clip_id: str, src: Path, *, model: str = "base",
             language: str = "", refresh: bool = False
             ) -> tuple[list[Word], bool]:
    """Cached word list for a clip. Returns ``(words, was_cached)``."""
    if not refresh:
        cached = load_cached(root, clip_id, model)
        if cached is not None:
            return cached, True
    words, meta = transcribe(src, model=model, language=language, work=root)
    save_cached(root, clip_id, model, words, meta)
    return words, False


def shift(words: Sequence[Word], by: float) -> list[Word]:
    """Move a clip-local word list onto the output clock."""
    return [Word(text=w.text, t0=w.t0 + by, t1=w.t1 + by) for w in words]


def window(words: Sequence[Word], start: float, end: float) -> list[Word]:
    """Only the words inside a clip's source range, re-based to zero."""
    out = []
    for w in words:
        if w.t1 <= start or w.t0 >= end:
            continue
        out.append(Word(text=w.text, t0=max(0.0, w.t0 - start),
                        t1=max(0.0, min(end, w.t1) - start)))
    return out
