"""Multi-view image → solid 3D body mesh with photo colors (local, no cloud).

Uses front (+ optional side + back) cutouts to loft elliptical cross-sections:
  - front silhouette → half-width (X) at each height
  - side silhouette → half-depth (Y) at each height
  - colors sampled from front/back photos by view angle

This is **not** Meshy-class topology, but it is a real 3D volume with the
photograph's details — not a melted mannequin UV or a paper-thin plate.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Optional

from omli.meshcore.mesh import MeshData, Submesh, recompute_normals


def multiview_to_mesh(
    front_path: str | Path,
    *,
    side_path: str | Path | None = None,
    back_path: str | Path | None = None,
    front_3q_path: str | Path | None = None,
    back_3q_path: str | Path | None = None,
    side_right_path: str | Path | None = None,
    max_side: int = 384,
    rings: int = 96,
    segments: int = 48,
    target_height_m: float = 1.80,
    use_rembg: bool = True,
    min_radius_m: float = 0.012,
) -> MeshData:
    """Build a textured solid body from a turnaround set (front + side + back + optional ¾)."""
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("multiview requires pillow + numpy") from exc

    front_path = Path(front_path)
    if not front_path.is_file():
        raise FileNotFoundError(str(front_path))

    max_side = max(64, min(int(max_side), 768))
    rings = max(16, min(int(rings), 256))
    segments = max(12, min(int(segments), 128))
    target_height_m = float(max(0.2, min(target_height_m, 10.0)))

    front_rgb, front_a, matte_f = _load_view(front_path, max_side, use_rembg)
    h, w = front_a.shape
    side_rgb = side_a = None
    back_rgb = back_a = None
    f3q_rgb = f3q_a = None
    b3q_rgb = b3q_a = None
    sr_rgb = sr_a = None
    matte_s = matte_b = matte_f3q = matte_b3q = matte_sr = None
    if side_path and Path(side_path).is_file():
        side_rgb, side_a, matte_s = _load_view(Path(side_path), max_side, use_rembg)
    if back_path and Path(back_path).is_file():
        back_rgb, back_a, matte_b = _load_view(Path(back_path), max_side, use_rembg)
    if front_3q_path and Path(front_3q_path).is_file():
        f3q_rgb, f3q_a, matte_f3q = _load_view(Path(front_3q_path), max_side, use_rembg)
    if back_3q_path and Path(back_3q_path).is_file():
        b3q_rgb, b3q_a, matte_b3q = _load_view(Path(back_3q_path), max_side, use_rembg)
    if side_right_path and Path(side_right_path).is_file():
        sr_rgb, sr_a, matte_sr = _load_view(Path(side_right_path), max_side, use_rembg)

    # Align side plates vertically to front (crop mismatch → thin/twisted loft)
    if side_a is not None:
        sh = int(round(_mask_centroid_row(front_a) - _mask_centroid_row(side_a)))
        if sh:
            side_a = __import__("numpy").roll(side_a, sh, axis=0)
            if side_rgb is not None:
                side_rgb = __import__("numpy").roll(side_rgb, sh, axis=0)
    if sr_a is not None:
        sh = int(round(_mask_centroid_row(front_a) - _mask_centroid_row(sr_a)))
        if sh:
            sr_a = __import__("numpy").roll(sr_a, sh, axis=0)
            if sr_rgb is not None:
                sr_rgb = __import__("numpy").roll(sr_rgb, sh, axis=0)

    # Width from front silhouette (core trims arms a bit)
    half_w = _row_half_extent_core(front_a, core=0.70)
    if f3q_a is not None:
        hw3 = _resample_1d(_row_half_extent_core(f3q_a, core=0.70), len(half_w))
        half_w = 0.7 * half_w + 0.3 * hw3
    # Depth from FULL side silhouette (not over-cored — thin depth = stick figure)
    if side_a is not None:
        half_d = _row_half_extent(side_a)  # full AP extent from side photo
        half_d = _resample_1d(half_d, len(half_w))
        if sr_a is not None:
            hdr = _resample_1d(_row_half_extent(sr_a), len(half_w))
            half_d = 0.5 * half_d + 0.5 * hdr
    else:
        half_d = half_w * 0.45

    n = len(half_w)
    # Subject vertical span only (ignore empty headroom/floor in the plate)
    row_mask = half_w > 0.5
    if not bool(row_mask.any()):
        raise ValueError("front matte empty — cannot build multiview mesh")
    rows_used = np.where(row_mask)[0]
    r0, r1 = int(rows_used[0]), int(rows_used[-1])
    span = max(r1 - r0, 1)
    px_to_m = target_height_m / span
    half_w_m = half_w * px_to_m
    half_d_m = half_d * px_to_m
    half_w_m = _smooth(half_w_m, k=7)
    half_d_m = _smooth(half_d_m, k=7)
    # Human proportions: torso depth should not be paper-thin
    torso = half_d_m[r0 : r1 + 1]
    if torso.size and float(np.median(torso)) < 0.12:
        half_d_m = half_d_m * (0.14 / max(float(np.median(torso)), 1e-3))
    half_w_m = np.maximum(half_w_m, min_radius_m)
    half_d_m = np.maximum(half_d_m, min_radius_m * 2.5)

    # Sample rings only across the subject rows (feet→head)
    row_idx = np.linspace(r0, r1, rings)
    mesh = MeshData()
    ring_starts: list[int] = []

    for ri, rfloat in enumerate(row_idx):
        r = int(round(float(rfloat)))
        r = max(0, min(n - 1, r))
        v = 1.0 - (r + 0.5) / n
        # Map subject row range to Z height 0..target
        z = target_height_m * (1.0 - (r - r0) / span)
        rw = float(half_w_m[r])
        rd = float(half_d_m[r])
        if half_w[r] < 0.5:
            rw = min_radius_m
            rd = min_radius_m * 2.0

        ring_starts.append(mesh.vertex_count())
        for s in range(segments):
            ang = 2.0 * math.pi * s / segments
            # Stable ellipse, no per-ring rotation (prevents screw/twist look)
            x = rw * math.cos(ang)
            y = -rd * math.sin(ang)
            # view factor: front-facing when sin(ang) > 0 with our y=-rd*sin → front is +sin
            # ang=π/2 → cos=0 sin=1 → y=-rd (front). front_w = sin(ang)
            front_w = max(0.0, math.sin(ang))
            back_w = max(0.0, -math.sin(ang))
            # Sample colors from the nearest turnaround view(s)
            u_front = float(min(1.0, max(0.0, 0.5 + (x / max(rw * 2.2, 1e-6)))))
            col = _sample_rgba(front_rgb, front_a, u_front, v)
            # ¾ front for oblique forward angles
            if f3q_rgb is not None and front_w > 0.25 and abs(math.cos(ang)) > 0.25:
                u3 = float(min(1.0, max(0.0, 0.5 + 0.45 * math.cos(ang))))
                c3 = _sample_rgba(f3q_rgb, f3q_a, u3, v)
                t3 = min(1.0, abs(math.cos(ang)) * 0.85)
                col = tuple(col[i] * (1.0 - t3) + c3[i] * t3 for i in range(4))  # type: ignore[misc]
            if back_rgb is not None and back_w > front_w:
                u_back = 1.0 - u_front
                col_b = _sample_rgba(back_rgb, back_a, u_back, v)
                t = back_w / max(front_w + back_w, 1e-6)
                if b3q_rgb is not None:
                    c3b = _sample_rgba(b3q_rgb, b3q_a, u_back, v)
                    col_b = tuple(0.55 * col_b[i] + 0.45 * c3b[i] for i in range(4))  # type: ignore[misc]
                col = tuple(col[i] * (1.0 - t) + col_b[i] * t for i in range(4))  # type: ignore[misc]
            elif side_rgb is not None and abs(math.cos(ang)) > 0.55:
                u_s = float(min(1.0, max(0.0, 0.5 + 0.45 * math.sin(ang))))
                # Right-facing uses side_right if available
                if math.cos(ang) < 0 and sr_rgb is not None:
                    col_s = _sample_rgba(sr_rgb, sr_a, u_s, v)
                else:
                    col_s = _sample_rgba(side_rgb, side_a, u_s, v)
                t = min(1.0, abs(math.cos(ang)))
                col = tuple(col[i] * (1.0 - 0.65 * t) + col_s[i] * (0.65 * t) for i in range(4))  # type: ignore[misc]

            # Cylindrical UV for engines that sample textures
            u_cyl = s / segments
            mesh.add_vertex(
                (x, y, z),
                uv=(u_cyl, v),
                color=(float(col[0]), float(col[1]), float(col[2]), float(col[3])),
            )

    # Stitch rings
    for ri in range(len(ring_starts) - 1):
        a0 = ring_starts[ri]
        b0 = ring_starts[ri + 1]
        for s in range(segments):
            s2 = (s + 1) % segments
            # CCW from outside
            mesh.add_triangle(a0 + s, b0 + s, b0 + s2)
            mesh.add_triangle(a0 + s, b0 + s2, a0 + s2)

    # Caps (top + bottom) with fan
    if ring_starts:
        top = ring_starts[0]
        bot = ring_starts[-1]
        # top center
        z_top = mesh.positions[top][2]
        c_top = mesh.add_vertex(
            (0.0, 0.0, z_top + min_radius_m * 0.5),
            uv=(0.5, 1.0),
            color=_sample_rgba(front_rgb, front_a, 0.5, 0.98),
        )
        z_bot = mesh.positions[bot][2]
        c_bot = mesh.add_vertex(
            (0.0, 0.0, max(0.0, z_bot - min_radius_m * 0.2)),
            uv=(0.5, 0.0),
            color=_sample_rgba(front_rgb, front_a, 0.5, 0.02),
        )
        for s in range(segments):
            s2 = (s + 1) % segments
            mesh.add_triangle(c_top, top + s2, top + s)  # top faces up-ish
            mesh.add_triangle(c_bot, bot + s, bot + s2)

    # Feet on Z=0
    lo, _ = mesh.bounds()
    mesh.positions = [(p[0], p[1], p[2] - lo[2]) for p in mesh.positions]
    # Scale height exactly
    h_now = mesh.size()[2]
    if h_now > 1e-6:
        s = target_height_m / h_now
        mesh.positions = [(p[0] * s, p[1] * s, p[2] * s) for p in mesh.positions]
        lo, _ = mesh.bounds()
        mesh.positions = [(p[0], p[1], p[2] - lo[2]) for p in mesh.positions]

    recompute_normals(mesh)
    mesh.submeshes = [Submesh("body", "photo", 0, mesh.triangle_count())]
    mesh.meta = {
        "name": front_path.stem,
        "method": "multiview_loft",
        "source_front": str(front_path.resolve()),
        "source_side": str(Path(side_path).resolve()) if side_path else None,
        "source_back": str(Path(back_path).resolve()) if back_path else None,
        "source_front_3q": str(Path(front_3q_path).resolve()) if front_3q_path else None,
        "source_back_3q": str(Path(back_3q_path).resolve()) if back_3q_path else None,
        "source_side_right": str(Path(side_right_path).resolve()) if side_right_path else None,
        "matte": {
            "front": matte_f,
            "side": matte_s,
            "back": matte_b,
            "front_3q": matte_f3q,
            "back_3q": matte_b3q,
            "side_right": matte_sr,
        },
        "rings": rings,
        "segments": segments,
        "vertex_count": mesh.vertex_count(),
        "triangle_count": mesh.triangle_count(),
        "target_height_m": target_height_m,
    }
    return mesh


# ── helpers ──────────────────────────────────────────────────────────────────


def _load_view(path: Path, max_side: int, use_rembg: bool):
    import numpy as np
    from PIL import Image

    from omli.meshlab.relief import _matte

    img = Image.open(path).convert("RGB")
    w0, h0 = img.size
    scale = min(1.0, max_side / max(w0, h0))
    w = max(32, int(w0 * scale))
    h = max(32, int(h0 * scale))
    img_s = img.resize((w, h), Image.Resampling.LANCZOS)
    rgb, alpha, method = _matte(img_s, use_rembg=use_rembg)
    return rgb, alpha, method


def _row_half_extent(alpha, axis: str = "x"):
    """For each image row, half-width of subject in pixels (full silhouette)."""
    import numpy as np

    mask = alpha > 0.25
    h, w = mask.shape
    half = np.zeros(h, dtype=np.float64)
    for i in range(h):
        cols = np.where(mask[i])[0]
        if cols.size == 0:
            half[i] = 0.0
        else:
            half[i] = 0.5 * float(cols.max() - cols.min() + 1)
    return half


def _mask_centroid_row(alpha) -> float:
    import numpy as np

    mask = alpha > 0.25
    ys, xs = np.where(mask)
    if ys.size == 0:
        return alpha.shape[0] * 0.5
    return float(ys.mean())


def _align_mask_vertical(src_a, ref_a):
    """Shift src mask so its vertical centroid matches ref (same plate framing)."""
    import numpy as np

    shift = int(round(_mask_centroid_row(ref_a) - _mask_centroid_row(src_a)))
    if shift == 0:
        return src_a
    return np.roll(src_a, shift, axis=0)


def _align_rgb_vertical(src_rgb, src_a, ref_a):
    import numpy as np

    shift = int(round(_mask_centroid_row(ref_a) - _mask_centroid_row(src_a)))
    if shift == 0:
        return src_rgb
    return np.roll(src_rgb, shift, axis=0)


def _row_half_extent_core(alpha, core: float = 0.55):
    """Half-width of the dense central mass (ignores outstretched arms/cape).

    For each row, take the central ``core`` fraction of subject pixels by column
    quantile so a T-pose or wide sleeve does not inflate the whole torso radius.
    """
    import numpy as np

    mask = alpha > 0.25
    h, w = mask.shape
    half = np.zeros(h, dtype=np.float64)
    lo_q = (1.0 - core) / 2.0
    hi_q = 1.0 - lo_q
    for i in range(h):
        cols = np.where(mask[i])[0]
        if cols.size < 3:
            half[i] = 0.5 * float(cols.size)
            continue
        c0 = float(np.quantile(cols, lo_q))
        c1 = float(np.quantile(cols, hi_q))
        half[i] = 0.5 * max(1.0, c1 - c0 + 1.0)
    return half


def _resample_1d(arr, n: int):
    import numpy as np

    if len(arr) == n:
        return arr.astype(np.float64)
    x_old = np.linspace(0.0, 1.0, len(arr))
    x_new = np.linspace(0.0, 1.0, n)
    return np.interp(x_new, x_old, arr.astype(np.float64))


def _smooth(arr, k: int = 5):
    import numpy as np

    if k <= 1:
        return arr
    pad = k // 2
    xp = np.pad(arr, (pad, pad), mode="edge")
    ker = np.ones(k) / k
    return np.convolve(xp, ker, mode="valid")


def _sample_rgba(rgb, alpha, u: float, v: float) -> tuple[float, float, float, float]:
    """Bilinear sample; u,v in 0..1 with v=1 at top of image."""
    import numpy as np

    h, w = rgb.shape[:2]
    x = u * (w - 1)
    y = (1.0 - v) * (h - 1)
    x0 = int(max(0, min(w - 1, math.floor(x))))
    y0 = int(max(0, min(h - 1, math.floor(y))))
    x1 = min(w - 1, x0 + 1)
    y1 = min(h - 1, y0 + 1)
    tx = x - x0
    ty = y - y0

    def at(yy, xx):
        r, g, b = rgb[yy, xx]
        a = float(alpha[yy, xx]) if alpha is not None else 1.0
        return np.array([r, g, b, a], dtype=np.float64)

    c = (
        at(y0, x0) * (1 - tx) * (1 - ty)
        + at(y0, x1) * tx * (1 - ty)
        + at(y1, x0) * (1 - tx) * ty
        + at(y1, x1) * tx * ty
    )
    # If transparent, use a neutral skin/cloth fallback so holes aren't black voids
    if c[3] < 0.15:
        return (0.55, 0.48, 0.42, 1.0)
    return (float(c[0]), float(c[1]), float(c[2]), 1.0)
