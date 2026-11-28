"""Generate an alpha matte per clip, once, and cache it as frames on disk.

This is the reframing that made AI matting affordable. Measured on this
machine, CPU-only:

    u2netp              0.21 s/frame   ->  6.3 min per 60s of video
    isnet-general-use   0.99 s/frame   -> 29.8 min per 60s

Against that, the entire 4-layer composite render costs 1.4 min per 60s. So
matting is 4.5x to 21x the cost of everything else - **as an effect**. As an
asset generation step it costs nothing per render: generate once, cache the
frames, and the compositor reads a PNG like any other mask.

That is why ``masks.py`` only ever *reads* mattes. Nothing in the render path
runs a model.

The GPU on this machine cannot help as things stand: a GTX 1660 is present but
torch is the CPU-only build and onnxruntime exposes no CUDA provider. Enabling
it is a project of its own, and the cached design means it is never blocking.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import numpy as np

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

#: Default because it is 4.7x faster than the alternatives at a quality that
#: survives being used as a mask rather than as a final cutout.
DEFAULT_MODEL = "u2netp"

#: Mattes are generated at reduced height and upscaled at composite time. A
#: matte is a soft region, not a texture - the same reasoning that made blurs
#: cheap. Halving the height roughly quarters the model's work.
DEFAULT_HEIGHT = 480


class MatteError(RuntimeError):
    pass


def available() -> tuple[bool, str]:
    try:
        import rembg  # noqa: F401
    except ImportError:
        return False, "rembg is not installed - pip install rembg (the editlab extra)"
    return True, ""


@dataclass
class MatteResult:
    matte_id: str = ""
    root: str = ""
    frames: int = 0
    model: str = ""
    height: int = 0
    elapsed_s: float = 0.0
    per_frame_s: float = 0.0
    ok: bool = False
    error: str = ""
    cached: bool = False


def matte_dir(root: Path, matte_id: str) -> Path:
    return root / matte_id


def meta_path(root: Path, matte_id: str) -> Path:
    return matte_dir(root, matte_id) / "matte.json"


def existing(root: Path, matte_id: str) -> dict[str, Any] | None:
    p = meta_path(root, matte_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def matte_id_for(clip_id: str, src_in: float, duration: float,
                 model: str = DEFAULT_MODEL) -> str:
    """Stable id: the same span of the same clip reuses the same matte."""
    return f"{clip_id}_{src_in:.2f}-{src_in + duration:.2f}_{model}"


def generate(src: Path, out_root: Path, matte_id: str, *,
             src_in: float = 0.0, duration: float = 0.0, fps: int = 30,
             model: str = DEFAULT_MODEL, height: int = DEFAULT_HEIGHT,
             refresh: bool = False, progress=None) -> MatteResult:
    """Decode the span, matte every frame, write PNGs. Slow, and cached."""
    res = MatteResult(matte_id=matte_id, model=model, height=height)
    out = matte_dir(out_root, matte_id)
    res.root = str(out)

    prior = existing(out_root, matte_id)
    if prior and not refresh:
        res.frames = int(prior.get("frames") or 0)
        res.ok = res.frames > 0
        res.cached = True
        return res

    ok, why = available()
    if not ok:
        res.error = why
        return res
    if not src.exists():
        res.error = f"source missing: {src}"
        return res

    from PIL import Image
    from rembg import new_session, remove

    out.mkdir(parents=True, exist_ok=True)
    started = time.time()

    cmd = ["ffmpeg", "-v", "error"]
    if src_in:
        cmd += ["-ss", f"{src_in:.3f}"]
    cmd += ["-i", str(src)]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vf", f"fps={fps},scale=-2:{height}",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0:s=x", str(src)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=NO_WINDOW)
    try:
        sw, sh = (int(v) for v in (probe.stdout or "").strip().split("\n")[0].split("x")[:2])
    except ValueError:
        res.error = "could not read the source frame size"
        return res
    mw = int(round(sw * (height / sh) / 2)) * 2
    frame_bytes = mw * height * 3

    session = new_session(model)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=NO_WINDOW)
    n = 0
    try:
        import cv2
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            arr = np.frombuffer(buf, np.uint8).reshape(height, mw, 3)
            cut = remove(Image.fromarray(arr), session=session)
            alpha = np.array(cut.split()[-1])
            cv2.imwrite(str(out / f"{n:06d}.png"), alpha)
            n += 1
            if progress and n % 10 == 0:
                progress(n)
    finally:
        if proc.stdout:
            proc.stdout.close()
        proc.wait()

    res.frames = n
    res.elapsed_s = round(time.time() - started, 1)
    res.per_frame_s = round(res.elapsed_s / max(1, n), 3)
    res.ok = n > 0
    if not res.ok:
        res.error = "no frames were matted"
        return res

    meta_path(out_root, matte_id).write_text(json.dumps({
        "matte_id": matte_id, "source": str(src), "model": model,
        "height": height, "width": mw, "fps": fps,
        "src_in": src_in, "duration": duration,
        "frames": n, "elapsed_s": res.elapsed_s,
        "per_frame_s": res.per_frame_s,
    }, indent=1), encoding="utf-8")
    return res


def estimate(duration_s: float, fps: int = 30,
             model: str = DEFAULT_MODEL) -> float:
    """Seconds this will take, from the measured per-frame cost.

    Reported before starting because a matte is the one operation in the whole
    lab that can run for half an hour, and it should never be a surprise.
    """
    # Measured END TO END at the reduced height, including decode and PNG
    # write - not the bare model call. An earlier version discounted the
    # full-res model timing by 0.45 and underestimated a real run by 2.7x,
    # which defeats the point of reporting an estimate at all.
    per_frame = {"u2netp": 0.30, "isnet-general-use": 1.15}.get(model, 0.6)
    return duration_s * fps * per_frame
