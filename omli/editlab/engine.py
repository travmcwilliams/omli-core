"""Render a project. Routes to a lane, feeds it, and writes the ledger row.

The cv2 lane pulls frames rather than streaming one file: at any output instant
several clips may be live on different layers, each at a different point in a
different source. A per-clip reader with its own ffmpeg process, advanced in
output order, is what makes that tractable without seeking on every frame.

The ffmpeg lane delegates to the same per-shot filterchain approach Reel Lab
proved, because for an uncomposited timeline that is both faster and already
tested.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import numpy as np

from omli.editlab import audio as aud
from omli.editlab import effects as fx
from omli.editlab import router as rt
from omli.editlab import text as txt
from omli.editlab.compositor import BLUR_SIGMA, composite_frame
from omli.editlab.document import Clip, Project

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

VCODEC = ("-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p")
ACODEC = ("-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2")


class RenderError(RuntimeError):
    pass


def ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise RenderError("ffmpeg is not on PATH")
    return found


@dataclass
class RenderResult:
    name: str
    output: str = ""
    lane: str = ""
    reasons: list[str] = field(default_factory=list)
    frames: int = 0
    seconds: float = 0.0
    bytes: int = 0
    elapsed_s: float = 0.0
    fps: float = 0.0
    has_audio: bool = False
    cues: int = 0
    ok: bool = False
    error: str = ""


class ClipReader:
    """Decoded frames for one clip, in output order.

    Opens ffmpeg once with ``-ss`` at the clip's source in-point and reads
    forward. Speed is handled by asking for a source time and skipping or
    repeating frames, which is cheaper and more robust than an ffmpeg filter
    per clip and keeps the timing arithmetic in one place.
    """

    def __init__(self, path: Path, clip: Clip, w: int, h: int, fps: int):
        self.path, self.clip = path, clip
        self.w, self.h, self.fps = w, h, fps
        #: the SOURCE's own dimensions - decoding happens at native size and
        #: all framing is left to the compositor's fit(). Scaling in the
        #: decoder is what caused frames to misalign: an aspect-preserving
        #: scale emits e.g. 1080x608 while the reader expected 1080x1920, so
        #: every read spanned parts of several frames and the picture skewed.
        self.src_w = 0
        self.src_h = 0
        self._proc: subprocess.Popen | None = None
        self._frame: np.ndarray | None = None
        self._index = -1
        self._eof = False

    def probe(self) -> tuple[int, int]:
        """Native frame size. Read once; the buffer maths depends on it."""
        if self.src_w and self.src_h:
            return self.src_w, self.src_h
        probe = shutil.which("ffprobe")
        if not probe:
            raise RenderError("ffprobe is not on PATH")
        proc = subprocess.run(
            [probe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x",
             str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NO_WINDOW, text=True)
        raw = (proc.stdout or "").strip().split("\n")[0]
        try:
            sw, sh = (int(v) for v in raw.split("x")[:2])
        except ValueError:
            raise RenderError(
                f"could not read frame size of {self.path} (got {raw!r})") from None
        self.src_w, self.src_h = sw, sh
        return sw, sh

    def open(self) -> None:
        if self._proc is not None:
            return
        if not self.path.exists():
            raise RenderError(f"source missing for clip {self.clip.id}: {self.path}")
        self.probe()
        rate = self.clip.speed if self.clip.speed and self.clip.speed > 0 else 1.0
        src_fps = max(1.0, float(self.fps) * rate)
        cmd = [ffmpeg_bin(), "-v", "error"]
        if self.clip.src_in:
            cmd += ["-ss", f"{float(self.clip.src_in):.3f}"]
        cmd += ["-i", str(self.path),
                "-vf", f"fps={src_fps:.6f}",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL,
                                      creationflags=NO_WINDOW)

    def _read_one(self) -> np.ndarray | None:
        assert self._proc is not None and self._proc.stdout is not None
        want = self.src_w * self.src_h * 3
        buf = self._proc.stdout.read(want)
        if len(buf) < want:
            self._eof = True
            return None
        return np.frombuffer(buf, np.uint8).reshape(self.src_h, self.src_w, 3)

    def at(self, index: int) -> np.ndarray | None:
        """Frame for output frame ``index`` within this clip (0-based)."""
        self.open()
        while self._index < index and not self._eof:
            nxt = self._read_one()
            if nxt is None:
                break
            self._frame = nxt
            self._index += 1
        # at EOF the last frame holds, which freezes rather than showing black
        return self._frame

    def close(self) -> None:
        if self._proc is not None:
            if self._proc.stdout:
                self._proc.stdout.close()
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover
                self._proc.kill()
            self._proc = None


def render_cv2(proj: Project, library: Mapping[str, Any], out_path: Path, *,
               matte_root: Path | None = None,
               fit_mode: str = "blur",
               cues: Sequence[Any] | None = None,
               caption_style: Mapping[str, Any] | None = None,
               progress=None) -> RenderResult:
    """Composite every frame and pipe it to an encoder."""
    started = time.time()
    w, h = proj.resolution
    total = int(round(proj.duration * proj.fps))
    res = RenderResult(name=proj.name, output=str(out_path), lane=rt.CV2)
    if total <= 0:
        res.error = "project has no duration"
        return res

    readers: dict[str, ClipReader] = {}
    for c in proj.video_clips():
        src = library.get(c.clip_id)
        path = Path(getattr(src, "path", "") or c.source)
        readers[c.id] = ClipReader(path, c, w, h, proj.fps)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    enc = subprocess.Popen(
        [ffmpeg_bin(), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{w}x{h}", "-r", str(proj.fps), "-i", "-", *VCODEC, str(out_path)],
        stdin=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)

    try:
        for i in range(total):
            t = i / proj.fps
            sources: dict[str, np.ndarray] = {}
            for c in proj.clips_at(t):
                local = int(round((t - float(c.t0)) * proj.fps))
                frame = readers[c.id].at(local)
                if frame is not None:
                    sources[c.id] = frame
            frame = composite_frame(proj, t, sources, frame_index=i,
                                    matte_root=matte_root, fit_mode=fit_mode)
            for cue in (cues or []):
                frame = txt.draw(frame, cue, t, caption_style)
            assert enc.stdin is not None
            enc.stdin.write(frame.tobytes())
            if progress and i % 30 == 0:
                progress(i, total)
        res.frames = total
    except BrokenPipeError:
        res.error = "encoder closed the pipe - " + _drain(enc)
        return res
    finally:
        for r in readers.values():
            r.close()
        if enc.stdin:
            enc.stdin.close()
        enc.wait()

    if enc.returncode != 0:
        res.error = _drain(enc) or "encoder failed"
        return res

    res.ok = out_path.exists()
    res.bytes = out_path.stat().st_size if res.ok else 0
    res.seconds = total / proj.fps
    res.elapsed_s = round(time.time() - started, 1)
    res.fps = round(total / max(1e-6, time.time() - started), 1)
    return res


def _drain(proc: subprocess.Popen) -> str:
    try:
        return (proc.stderr.read().decode("utf-8", "replace").strip()[:400]
                if proc.stderr else "")
    except Exception:  # pragma: no cover
        return ""


def ffmpeg_chain(clip: Clip, w: int, h: int, fit_mode: str = "blur") -> str:
    """The filter string for one clip in the ffmpeg lane."""
    parts: list[str] = []
    rate = clip.speed if clip.speed and clip.speed > 0 else 1.0
    if rate != 1.0:
        parts.append(f"setpts={1.0 / rate:.6f}*PTS")
    for ref in clip.effects:
        if not ref.enabled:
            continue
        effect = fx.get(ref.name)
        if effect.ffmpeg is None:
            raise RenderError(
                f"effect {ref.name!r} has no ffmpeg lane but the router chose it")
        s = effect.ffmpeg(effect.resolve(ref.params, float(clip.t0)))
        if s:
            parts.append(s)
    parts.append(fit_filter(w, h, fit_mode))
    parts.append("format=yuv420p")
    return ",".join(p for p in parts if p)


def fit_filter(w: int, h: int, mode: str) -> str:
    """The ffmpeg-lane equivalent of compositor.fit().

    These two MUST agree. They did not on the first build - this lane padded
    black while the compositor blur-filled, so the same document rendered as
    two different films depending on whether it happened to contain a mask.
    That is exactly the failure the lane-conformance test exists to catch.
    """
    if mode == "crop":
        return (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}")
    if mode == "pad":
        return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
    # blur: the whole frame over a blurred, zoomed copy of itself
    return (f"split=2[bg][fg];"
            f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},gblur=sigma={BLUR_SIGMA:g}[bgb];"
            f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2")


def render_ffmpeg(proj: Project, library: Mapping[str, Any], out_path: Path, *,
                  work_dir: Path, fit_mode: str = "blur") -> RenderResult:
    """Per-clip filterchains, then a stream-copy concat. Reel Lab's proven path."""
    started = time.time()
    w, h = proj.resolution
    res = RenderResult(name=proj.name, output=str(out_path), lane=rt.FFMPEG)

    ordered = sorted(proj.video_clips(), key=lambda c: float(c.t0))
    if not ordered:
        res.error = "project has no clips"
        return res

    work_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    for i, clip in enumerate(ordered):
        src = library.get(clip.clip_id)
        path = Path(getattr(src, "path", "") or clip.source)
        if not path.exists():
            res.error = f"clip {clip.id}: source missing at {path}"
            return res
        part = work_dir / f"{proj.name}-{i:03d}.mp4"
        cmd = [ffmpeg_bin(), "-y", "-v", "error"]
        if clip.src_in:
            cmd += ["-ss", f"{float(clip.src_in):.3f}"]
        # -frames:v, NOT -t. A duration lets ffmpeg round up to one extra
        # frame per clip, and the concat accumulates it: measured as cuts
        # drifting +0.033s per shot (exactly one frame at 30fps) until the
        # ffmpeg lane sat 0.23s behind the cv2 lane by the end of the reel.
        # An explicit frame count cannot drift.
        frames = max(1, int(round(clip.duration * proj.fps)))
        cmd += ["-i", str(path),
                "-vf", ffmpeg_chain(clip, w, h, fit_mode),
                "-an", "-r", str(proj.fps), "-frames:v", str(frames), *VCODEC,
                "-video_track_timescale", "90000", str(part)]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=NO_WINDOW)
        if proc.returncode != 0 or not part.exists():
            res.error = (proc.stderr or b"").decode("utf-8", "replace").strip()[:400]
            return res
        parts.append(part)

    listing = work_dir / f"{proj.name}.concat.txt"
    listing.write_text(
        "\n".join(f"file '{p.resolve().as_posix()}'" for p in parts) + "\n",
        encoding="utf-8")
    proc = subprocess.run(
        [ffmpeg_bin(), "-y", "-v", "error", "-f", "concat", "-safe", "0",
         "-i", str(listing), "-c", "copy", str(out_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    listing.unlink(missing_ok=True)
    for p in parts:
        p.unlink(missing_ok=True)
    if proc.returncode != 0:
        res.error = (proc.stderr or b"").decode("utf-8", "replace").strip()[:400]
        return res

    res.ok = out_path.exists()
    res.bytes = out_path.stat().st_size if res.ok else 0
    res.frames = int(round(proj.duration * proj.fps))
    res.seconds = proj.duration
    res.elapsed_s = round(time.time() - started, 1)
    res.fps = round(res.frames / max(1e-6, time.time() - started), 1)
    return res


def render(proj: Project, library: Mapping[str, Any], out_path: Path, *,
           work_dir: Path, matte_root: Path | None = None,
           fit_mode: str = "blur", force_lane: str = "",
           cues: Sequence[Any] | None = None,
           caption_style: Mapping[str, Any] | None = None,
           target_lufs: float | None = aud.TARGET_LUFS,
           ceiling_dbfs: float = aud.PEAK_CEILING_DBFS,
           with_audio: bool = True,
           progress=None) -> RenderResult:
    """Route, render picture, mix sound, mux. ``force_lane`` is for conformance.

    Audio is mixed once by its own path regardless of the video lane, so a
    project sounds identical either way - one fewer thing that can diverge.
    """
    decision = rt.route(proj)
    lane = force_lane or decision.lane
    work_dir.mkdir(parents=True, exist_ok=True)
    silent = work_dir / f"{proj.name}.silent.mp4"

    if lane == rt.FFMPEG:
        res = render_ffmpeg(proj, library, silent, work_dir=work_dir,
                            fit_mode=fit_mode)
    else:
        res = render_cv2(proj, library, silent, matte_root=matte_root,
                         fit_mode=fit_mode, cues=cues,
                         caption_style=caption_style, progress=progress)
    res.lane = lane
    res.reasons = decision.reasons
    res.cues = len(cues or [])
    if not res.ok:
        silent.unlink(missing_ok=True)
        res.output = str(out_path)
        return res

    if with_audio:
        wav = work_dir / f"{proj.name}.mix.wav"
        try:
            res.has_audio = aud.render_mix(
                proj, library, wav, target_lufs=target_lufs,
                ceiling_dbfs=ceiling_dbfs)
        except aud.AudioError as exc:
            res.error = f"audio: {exc}"
            silent.unlink(missing_ok=True)
            return res
        if res.has_audio:
            try:
                aud.mux(silent, wav, out_path)
            except aud.AudioError as exc:
                res.error = f"mux: {exc}"
                return res
            finally:
                wav.unlink(missing_ok=True)
                silent.unlink(missing_ok=True)
        else:
            silent.replace(out_path)
    else:
        silent.replace(out_path)

    res.output = str(out_path)
    res.ok = out_path.exists()
    res.bytes = out_path.stat().st_size if res.ok else 0
    return res


def append_ledger(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(row)
    row.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


#: path -> (w, h). A scrub asks for a frame on every move and the dimensions
#: never change, so probing per request wasted 74 ms of every preview.
_DIMS: dict[str, tuple[int, int]] = {}


def source_dims(path: Path) -> tuple[int, int] | None:
    key = str(path)
    if key in _DIMS:
        return _DIMS[key]
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    pr = subprocess.run(
        [probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=NO_WINDOW)
    try:
        sw, sh = (int(v) for v in (pr.stdout or "").strip().splitlines()[0].split("x")[:2])
    except (ValueError, IndexError):
        return None
    if len(_DIMS) > 256:
        _DIMS.clear()
    _DIMS[key] = (sw, sh)
    return sw, sh


def grab_source_frame(path: Path, t: float, timeout: int = 60) -> np.ndarray | None:
    """One decoded frame at source time ``t``. For preview, not for rendering.

    Uses a fast keyframe seek: a preview scrub asks for a new frame on every
    move, so accuracy to the nearest keyframe is the right trade. The render
    path decodes sequentially instead and is frame-exact.
    """
    if not path.exists():
        return None
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    pr = subprocess.run(
        [probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=NO_WINDOW)
    try:
        sw, sh = (int(v) for v in (pr.stdout or "").strip().split("\n")[0].split("x")[:2])
    except ValueError:
        return None
    out = subprocess.run(
        [ffmpeg_bin(), "-v", "error", "-ss", f"{max(0.0, float(t)):.3f}",
         "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
         "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        creationflags=NO_WINDOW)
    want = sw * sh * 3
    if len(out.stdout) < want:
        return None
    return np.frombuffer(out.stdout[:want], np.uint8).reshape(sh, sw, 3)


def preview_frame(proj: Project, library: Mapping[str, Any], t: float, *,
                  scale: float = 0.5, matte_root: Path | None = None,
                  fit_mode: str = "blur",
                  cues: Sequence[Any] | None = None,
                  caption_style: Mapping[str, Any] | None = None) -> np.ndarray:
    """Composite a single frame for the editor's viewer.

    This is the SAME compositor the render uses, at reduced resolution - which
    is the whole point of the server-side preview: what you see on pause is
    what will render, rather than a second approximation that drifts.
    """
    import cv2

    w, h = proj.resolution
    pw, ph = max(2, int(w * scale)), max(2, int(h * scale))
    shrunk = Project.from_dict({**proj.to_dict(), "resolution": [pw, ph]})

    sources: dict[str, np.ndarray] = {}
    for c in shrunk.clips_at(t):
        src = library.get(c.clip_id)
        path = Path(getattr(src, "path", "") or c.source)
        frame = grab_source_frame(path, c.src_at(t))
        if frame is not None:
            sources[c.id] = frame

    idx = int(round(float(t) * proj.fps))
    out = composite_frame(shrunk, t, sources, frame_index=idx,
                          matte_root=matte_root, fit_mode=fit_mode)
    for cue in (cues or []):
        out = txt.draw(out, cue, t, caption_style)
    return out


def encode_jpeg(frame: np.ndarray, quality: int = 82) -> bytes:
    import cv2
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RenderError("could not encode the preview frame")
    return buf.tobytes()
