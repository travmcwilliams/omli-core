"""Sampled-band cutout for Studio Cut Lab.

The human eyedrops KEEP (skin/clothes), LINE (the beige→grey band),
and BG (studio grey). Thresholds are derived from those samples — no
hardcoded fashion colors. Flood deletes only grey that reaches the frame.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable, Sequence

ROLES = ("keep", "line", "bg", "kill")
DEFAULT_LINE_CHROMA = 14.0
DEFAULT_LINE_RB = 14.0
DEFAULT_CLOSE_RADIUS = 14
DEFAULT_TOLERANCE = 0.0


@dataclass(frozen=True)
class Sample:
    role: str
    r: float
    g: float
    b: float
    x: float = 0.0
    y: float = 0.0

    def __post_init__(self) -> None:
        role = str(self.role or "").strip().lower()
        if role not in ROLES:
            raise ValueError(f"sample role must be one of {ROLES}, got {self.role!r}")
        object.__setattr__(self, "role", role)


@dataclass
class Thresholds:
    line_chroma: float
    line_rb: float
    leftover_hi: float
    bg_rgb: tuple[float, float, float]
    n_keep: int
    n_line: int
    n_bg: int
    mode: str = "band"
    tolerance: float = 0.0
    n_kill: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CutResult:
    keep: Any
    thresholds: Thresholds
    kept_frac: float
    sil_uv: list[list[float]] = field(default_factory=list)
    width: int = 0
    height: int = 0


def chroma_of(r: float, g: float, b: float) -> float:
    return max(r, g, b) - min(r, g, b)


def rb_of(r: float, g: float, b: float) -> float:
    return r - b


def lum_of(r: float, g: float, b: float) -> float:
    return (r + g + b) / 3.0


def parse_samples(raw: Iterable[dict | Sample]) -> list[Sample]:
    out: list[Sample] = []
    for item in raw or []:
        if isinstance(item, Sample):
            out.append(item)
            continue
        if not isinstance(item, dict):
            raise ValueError("each sample must be an object")
        out.append(
            Sample(
                role=str(item.get("role") or ""),
                r=float(item.get("r", 0)),
                g=float(item.get("g", 0)),
                b=float(item.get("b", 0)),
                x=float(item.get("x", 0)),
                y=float(item.get("y", 0)),
            )
        )
    return out


def derive_thresholds(
    samples: Sequence[Sample],
    corner_bg: tuple[float, float, float] | None = None,
) -> Thresholds:
    """LINE samples set the cooler-edge cut. BG samples set leftover grey."""
    keep_s = [s for s in samples if s.role == "keep"]
    line_s = [s for s in samples if s.role == "line"]
    bg_s = [s for s in samples if s.role == "bg"]

    if line_s:
        line_chroma = min(chroma_of(s.r, s.g, s.b) for s in line_s)
        line_rb = min(rb_of(s.r, s.g, s.b) for s in line_s)
    else:
        line_chroma, line_rb = DEFAULT_LINE_CHROMA, DEFAULT_LINE_RB

    if bg_s:
        bg_rgb = (
            sum(s.r for s in bg_s) / len(bg_s),
            sum(s.g for s in bg_s) / len(bg_s),
            sum(s.b for s in bg_s) / len(bg_s),
        )
    elif corner_bg is not None:
        bg_rgb = corner_bg
    else:
        bg_rgb = (158.0, 158.0, 156.0)

    leftover_hi = max(183.0, lum_of(*bg_rgb) + 20.0)
    return Thresholds(
        line_chroma=float(line_chroma),
        line_rb=float(line_rb),
        leftover_hi=float(leftover_hi),
        bg_rgb=(float(bg_rgb[0]), float(bg_rgb[1]), float(bg_rgb[2])),
        n_keep=len(keep_s),
        n_line=len(line_s),
        n_bg=len(bg_s),
    )


def _require_np():
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("cutlab requires numpy (pip install numpy pillow)") from exc
    return np


def _kill_samples(samples: Sequence[Sample]) -> list[Sample]:
    kills = [s for s in samples if s.role == "kill"]
    if kills:
        return kills
    return [s for s in samples if s.role == "bg"]


def match_kill_mask(rgb, samples: Sequence[Sample], tolerance: float = 0.0):
    """True where a pixel matches any KILL (or BG) sample.

    tolerance 0 = exact integer RGB. Otherwise Euclidean distance in 0–255.
    """
    np = _require_np()
    arr = np.asarray(rgb, dtype=np.float32)
    kills = _kill_samples(samples)
    if not kills:
        return np.zeros(arr.shape[:2], dtype=bool)
    hit = np.zeros(arr.shape[:2], dtype=bool)
    tol = max(0.0, float(tolerance))
    for s in kills:
        target = np.array([s.r, s.g, s.b], dtype=np.float32)
        if tol <= 0:
            hit |= np.all(np.round(arr) == np.round(target), axis=2)
        else:
            hit |= np.linalg.norm(arr - target, axis=2) <= tol
    return hit


def punch_studio_grey(
    rgb,
    keep,
    *,
    protos: Sequence[tuple[float, float, float]] = ((176.0, 174.0, 175.0), (180.0, 177.0, 176.0)),
    tolerance: float = 12.0,
    lum_hi: float = 186.0,
    chroma_hi: float = 8.0,
):
    """Delete leftover studio grey still sitting inside a keep mask (arm–waist, thighs).

    Skin (chroma) and bright shirt (lum) are left alone.
    """
    np = _require_np()
    arr = np.asarray(rgb, dtype=np.float32)
    mask = np.asarray(keep, dtype=bool)
    chroma = arr.max(axis=2) - arr.min(axis=2)
    lum = arr.mean(axis=2)
    hit = np.zeros(mask.shape, dtype=bool)
    for proto in protos:
        target = np.array(proto, dtype=np.float32)
        hit |= np.linalg.norm(arr - target, axis=2) <= float(tolerance)
    punch = mask & hit & (chroma < chroma_hi) & (lum > 150.0) & (lum < lum_hi)
    return _largest(mask & ~punch)


def cut_exact(
    rgb,
    samples: Sequence[Sample],
    *,
    tolerance: float = DEFAULT_TOLERANCE,
) -> CutResult:
    """Delete every pixel that is this color (or within tolerance). Nothing else."""
    np = _require_np()
    arr = np.asarray(rgb, dtype=np.float32)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError("rgb must be HxWx3")
    h, w = arr.shape[:2]
    kill = match_kill_mask(arr, samples, tolerance)
    keep = _largest(~kill)
    kills = _kill_samples(samples)
    if kills:
        bg = (
            sum(s.r for s in kills) / len(kills),
            sum(s.g for s in kills) / len(kills),
            sum(s.b for s in kills) / len(kills),
        )
    else:
        bg = tuple(float(x) for x in arr[:20, :20].mean(axis=(0, 1)))
    thr = Thresholds(
        line_chroma=0.0,
        line_rb=0.0,
        leftover_hi=0.0,
        bg_rgb=(float(bg[0]), float(bg[1]), float(bg[2])),
        n_keep=sum(1 for s in samples if s.role == "keep"),
        n_line=sum(1 for s in samples if s.role == "line"),
        n_bg=sum(1 for s in samples if s.role == "bg"),
        mode="exact",
        tolerance=float(tolerance),
        n_kill=len(kills),
    )
    return CutResult(
        keep=keep,
        thresholds=thr,
        kept_frac=float(keep.mean()),
        sil_uv=_silhouette_uv(keep),
        width=int(w),
        height=int(h),
    )


def cut_rgb(
    rgb,
    samples: Sequence[Sample],
    *,
    close_radius: int = DEFAULT_CLOSE_RADIUS,
    mode: str = "auto",
    tolerance: float = DEFAULT_TOLERANCE,
) -> CutResult:
    """``exact`` deletes pixels matching eyedropped colors. ``band`` is the line cut."""
    mode = (mode or "auto").strip().lower()
    if mode == "exact" or (mode == "auto" and _kill_samples(samples)):
        return cut_exact(rgb, samples, tolerance=tolerance)
    np = _require_np()
    arr = np.asarray(rgb, dtype=np.float32)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError("rgb must be HxWx3")
    h, w = arr.shape[:2]
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    chroma = arr.max(axis=2) - arr.min(axis=2)
    rb = r - b
    lum = arr.mean(axis=2)
    corner = tuple(float(x) for x in arr[:20, :20].mean(axis=(0, 1)))
    thr = derive_thresholds(samples, corner_bg=corner)

    on_line = (chroma >= thr.line_chroma) | (rb >= thr.line_rb)
    for s in samples:
        if s.role != "keep":
            continue
        # Any explicit KEEP sample that is flatter than the line still counts
        # (white shirt, beige lingerie).
        if chroma_of(s.r, s.g, s.b) < thr.line_chroma and rb_of(s.r, s.g, s.b) < thr.line_rb:
            dist = np.linalg.norm(arr - np.array([s.r, s.g, s.b], dtype=np.float32), axis=2)
            on_line = on_line | (dist <= 18.0)

    bg = np.array(thr.bg_rgb, dtype=np.float32)
    dist_bg = np.linalg.norm(arr - bg, axis=2)
    true_bg = (dist_bg < 22.0) & (chroma < 10.0) & (lum < lum_of(*thr.bg_rgb) + 18.0)
    cand = (lum > 162.0) & (chroma < 18.0) & ~true_bg
    grown = _propagate(on_line, on_line | cand)

    leftover_like = (lum < thr.leftover_hi) & (chroma < 8.0) & (lum > 150.0)
    walk = (~grown) | leftover_like
    kill = _flood_from_frame(walk)
    keep = ~kill
    keep = _largest(keep)
    if close_radius > 0:
        keep = keep | (_binary_close(keep, close_radius) & grown)
        keep = _largest(keep)

    sil = _silhouette_uv(keep)
    return CutResult(
        keep=keep,
        thresholds=thr,
        kept_frac=float(keep.mean()),
        sil_uv=sil,
        width=int(w),
        height=int(h),
    )


def highlight_rgb(rgb, keep):
    np = _require_np()
    vis = np.asarray(rgb, dtype=np.float32).copy()
    mag = np.array([255.0, 0.0, 255.0], dtype=np.float32)
    vis[~keep] = vis[~keep] * 0.2 + mag * 0.8
    border = keep & _dilate(~keep)
    vis[border] = np.array([255.0, 220.0, 0.0], dtype=np.float32)
    return vis.clip(0, 255).astype(np.uint8)


def cut_rgba(rgb, keep):
    np = _require_np()
    arr = np.asarray(rgb, dtype=np.uint8)
    alpha = (np.asarray(keep).astype(np.uint8) * 255)
    return np.dstack([arr[..., :3], alpha])


def encode_png(arr) -> bytes:
    from PIL import Image

    np = _require_np()
    a = np.asarray(arr)
    if a.ndim == 2:
        img = Image.fromarray(a, mode="L")
    elif a.shape[2] == 4:
        img = Image.fromarray(a, mode="RGBA")
    else:
        img = Image.fromarray(a[..., :3], mode="RGB")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def decode_image(data: bytes):
    from PIL import Image

    np = _require_np()
    img = Image.open(BytesIO(data)).convert("RGB")
    return np.asarray(img)


def load_image(path: str | Path):
    from PIL import Image

    np = _require_np()
    img = Image.open(path).convert("RGB")
    return np.asarray(img)


def save_cut(dest: Path, view: str, rgb, keep, sil_uv: list, thresholds: Thresholds) -> dict:
    import json

    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    view = "".join(c for c in view if c.isalnum() or c in ("-", "_")) or "view"
    cut_path = dest / f"cut_{view}.png"
    hl_path = dest / f"highlight_{view}.png"
    sil_path = dest / f"sil_{view}.json"
    cut_path.write_bytes(encode_png(cut_rgba(rgb, keep)))
    hl_path.write_bytes(encode_png(highlight_rgb(rgb, keep)))
    sil_path.write_text(
        json.dumps(
            {
                "w": int(keep.shape[1]),
                "h": int(keep.shape[0]),
                "uv": sil_uv,
                "line_chroma": thresholds.line_chroma,
                "line_rb": thresholds.line_rb,
                "leftover_hi": thresholds.leftover_hi,
            }
        ),
        encoding="utf-8",
    )
    return {
        "cut": str(cut_path),
        "highlight": str(hl_path),
        "sil": str(sil_path),
    }


def _propagate(seeds, mask):
    np = _require_np()
    try:
        from scipy import ndimage as ndi

        return ndi.binary_propagation(seeds, mask=mask)
    except Exception:
        h, w = mask.shape
        out = np.zeros((h, w), dtype=bool)
        q = deque()
        ys, xs = np.nonzero(seeds & mask)
        for y, x in zip(ys.tolist(), xs.tolist()):
            out[y, x] = True
            q.append((y, x))
        while q:
            y, x = q.popleft()
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not out[ny, nx]:
                    out[ny, nx] = True
                    q.append((ny, nx))
        return out


def _flood_from_frame(walk):
    np = _require_np()
    h, w = walk.shape
    kill = np.zeros((h, w), dtype=bool)
    q = deque()

    def seed(y: int, x: int) -> None:
        if walk[y, x] and not kill[y, x]:
            kill[y, x] = True
            q.append((y, x))

    for x in range(w):
        seed(0, x)
        seed(h - 1, x)
    for y in range(h):
        seed(y, 0)
        seed(y, w - 1)
    while q:
        y, x = q.popleft()
        for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
            if 0 <= ny < h and 0 <= nx < w and walk[ny, nx] and not kill[ny, nx]:
                kill[ny, nx] = True
                q.append((ny, nx))
    return kill


def _largest(keep):
    np = _require_np()
    try:
        from scipy import ndimage as ndi

        lab, n = ndi.label(keep)
        if n <= 0:
            return keep
        counts = np.bincount(lab.ravel())
        counts[0] = 0
        return lab == int(counts.argmax())
    except Exception:
        h, w = keep.shape
        seen = np.zeros((h, w), dtype=bool)
        best = None
        best_n = 0
        for y in range(h):
            for x in range(w):
                if not keep[y, x] or seen[y, x]:
                    continue
                q = deque([(y, x)])
                seen[y, x] = True
                cells = [(y, x)]
                while q:
                    cy, cx = q.popleft()
                    for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                        if 0 <= ny < h and 0 <= nx < w and keep[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            q.append((ny, nx))
                            cells.append((ny, nx))
                if len(cells) > best_n:
                    best_n = len(cells)
                    best = cells
        out = np.zeros((h, w), dtype=bool)
        if best:
            for y, x in best:
                out[y, x] = True
        return out


def _dilate(mask):
    np = _require_np()
    try:
        from scipy import ndimage as ndi

        return ndi.binary_dilation(mask)
    except Exception:
        h, w = mask.shape
        out = mask.copy()
        ys, xs = np.nonzero(mask)
        for y, x in zip(ys.tolist(), xs.tolist()):
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w:
                    out[ny, nx] = True
        return out


def _binary_close(mask, radius: int):
    np = _require_np()
    radius = max(0, int(radius))
    if radius == 0:
        return mask
    try:
        from skimage.morphology import closing, disk

        return closing(mask, disk(radius))
    except Exception:
        try:
            from scipy import ndimage as ndi

            struct = np.ones((radius * 2 + 1, radius * 2 + 1), dtype=bool)
            return ndi.binary_closing(mask, structure=struct)
        except Exception:
            return mask


def _silhouette_uv(keep) -> list[list[float]]:
    """Closed outline → UV (u right, v up) matching the Blender SNAP json."""
    np = _require_np()
    h, w = keep.shape
    try:
        from skimage.measure import approximate_polygon, find_contours

        cons = find_contours(keep.astype(np.float32), 0.5)
        if cons:
            cons = sorted(cons, key=len, reverse=True)
            poly = approximate_polygon(cons[0], tolerance=1.6)
            uv = [[float(x / w), float(1.0 - y / h)] for y, x in poly]
            if uv and uv[0] != uv[-1]:
                uv.append(uv[0])
            return uv
    except Exception:
        pass
    # Fallback: left+right envelope (what the cage projector actually uses).
    pts: list[tuple[int, int]] = []
    for y in range(h):
        xs = np.flatnonzero(keep[y])
        if len(xs):
            pts.append((int(xs[0]), y))
    for y in range(h - 1, -1, -1):
        xs = np.flatnonzero(keep[y])
        if len(xs):
            pts.append((int(xs[-1]), y))
    if not pts:
        return []
    step = max(1, len(pts) // 400)
    slim = pts[::step]
    if slim[-1] != pts[-1]:
        slim.append(pts[-1])
    uv = [[float(px / w), float(1.0 - py / h)] for px, py in slim]
    if uv[0] != uv[-1]:
        uv.append(uv[0])
    return uv
