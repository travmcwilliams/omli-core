"""Local image → depth-relief ``MeshData`` (authoring Z-up metres).

Produces a front-facing heightfield with UVs and vertex colors. This is **not**
a full AI reconstruction (no limbs/topology) — it is the free local path that
always works without cloud APIs. Output is ready for ``omli.meshcore`` GLB export
(Blender + Unreal Interchange both import glTF).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from omli.meshcore.mesh import MeshData, Submesh, recompute_normals


def image_to_relief_mesh(
    photo_path: str | Path,
    *,
    max_side: int = 320,
    depth_scale: float = 0.45,
    target_height_m: float = 1.80,
    use_rembg: bool = True,
) -> MeshData:
    """Build a textured relief mesh from a single image.

    Raises ``FileNotFoundError`` / ``ValueError`` / ``RuntimeError`` on hard failures.
    Soft-falls rembg → corner chroma matte when rembg is missing or broken.
    """
    try:
        import numpy as np
        from PIL import Image, ImageFilter
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "meshlab depth_relief requires Pillow and numpy "
            "(pip install pillow numpy scipy)"
        ) from exc

    photo_path = Path(photo_path)
    if not photo_path.is_file():
        raise FileNotFoundError(str(photo_path))

    max_side = max(32, min(int(max_side), 1024))
    depth_scale = float(max(0.01, min(depth_scale, 1.5)))
    target_height_m = float(max(0.05, min(target_height_m, 10.0)))

    img = Image.open(photo_path).convert("RGB")
    w0, h0 = img.size
    scale = min(1.0, max_side / max(w0, h0))
    w = max(32, int(w0 * scale))
    h = max(32, int(h0 * scale))
    img_s = img.resize((w, h), Image.Resampling.LANCZOS)

    rgb, alpha, matte_method = _matte(img_s, use_rembg=use_rembg)
    mask = alpha > 0.2
    if not bool(mask.any()):
        raise ValueError("matte produced empty subject — try a clearer subject/background")

    depth = _distance_depth(mask)
    lum = rgb.mean(axis=2)
    depth = np.clip(0.75 * depth + 0.25 * (1.0 - lum) * mask, 0.0, 1.0)
    depth = depth * depth_scale

    aspect = h / max(w, 1)
    # Authoring: X right, Y toward camera (depth negative), Z up (image top = high Z)
    xs = np.linspace(-0.5, 0.5, w, dtype=np.float64) * (target_height_m / max(aspect, 1e-6))
    zs = np.linspace(0.5, -0.5, h, dtype=np.float64) * target_height_m
    xx, zz = np.meshgrid(xs, zs)
    yy = -depth

    uu = np.linspace(0.0, 1.0, w, dtype=np.float64)
    vv = np.linspace(1.0, 0.0, h, dtype=np.float64)  # image top = v=1
    u_grid, v_grid = np.meshgrid(uu, vv)

    vidx = np.full((h, w), -1, dtype=np.int32)
    mesh = MeshData()
    for i in range(h):
        for j in range(w):
            if not mask[i, j]:
                continue
            r, g, b = (float(rgb[i, j, c]) for c in range(3))
            a = float(alpha[i, j])
            idx = mesh.add_vertex(
                (float(xx[i, j]), float(yy[i, j]), float(zz[i, j])),
                uv=(float(u_grid[i, j]), float(v_grid[i, j])),
                color=(r, g, b, a),
            )
            vidx[i, j] = idx

    for i in range(h - 1):
        for j in range(w - 1):
            a, b, c, d = vidx[i, j], vidx[i, j + 1], vidx[i + 1, j + 1], vidx[i + 1, j]
            if a < 0 or b < 0 or c < 0 or d < 0:
                continue
            # CCW when viewed from -Y (front)
            mesh.add_triangle(a, b, c)
            mesh.add_triangle(a, c, d)

    if mesh.triangle_count() == 0:
        raise ValueError("no faces after mask — subject too thin or matte failed")

    # Feet on Z=0
    lo, _hi = mesh.bounds()
    dz = -lo[2]
    mesh.positions = [(p[0], p[1], p[2] + dz) for p in mesh.positions]

    # Scale so tallest extent ≈ target_height_m (after feet fix height may be < image)
    size = mesh.size()
    h_now = max(size[2], 1e-6)
    s = target_height_m / h_now
    if abs(s - 1.0) > 1e-4:
        mesh.positions = [(p[0] * s, p[1] * s, p[2] * s) for p in mesh.positions]
        lo, _ = mesh.bounds()
        mesh.positions = [(p[0], p[1], p[2] - lo[2]) for p in mesh.positions]

    recompute_normals(mesh)
    mesh.submeshes = [Submesh("relief", "photo", 0, mesh.triangle_count())]
    # Embed full-resolution source photo as baseColorTexture for photographic detail
    # (vertex colors alone downsample; the PNG carries all pixels).
    mesh.meta = {
        "name": photo_path.stem,
        "method": "depth_relief",
        "source_image": str(photo_path.resolve()),
        "base_color_image": str(photo_path.resolve()),
        "matte_method": matte_method,
        "grid": [w, h],
        "depth_scale": depth_scale,
        "target_height_m": target_height_m,
        "vertex_count": mesh.vertex_count(),
        "triangle_count": mesh.triangle_count(),
    }
    return mesh


def _matte(img_s, *, use_rembg: bool) -> tuple[Any, Any, str]:
    import numpy as np
    from PIL import Image, ImageFilter

    if use_rembg:
        try:
            from rembg import remove

            rgba = remove(img_s)
            if rgba.mode != "RGBA":
                rgba = rgba.convert("RGBA")
            arr = np.asarray(rgba)
            alpha = arr[:, :, 3].astype(np.float64) / 255.0
            rgb = arr[:, :, :3].astype(np.float64) / 255.0
            return rgb, alpha, "rembg"
        except Exception:
            pass

    rgb = np.asarray(img_s, dtype=np.float64) / 255.0
    h_i, w_i = rgb.shape[:2]
    strip = max(4, min(h_i, w_i) // 20)
    corners = np.concatenate(
        [
            rgb[0:strip, 0:strip].reshape(-1, 3),
            rgb[0:strip, -strip:].reshape(-1, 3),
            rgb[-strip:, 0:strip].reshape(-1, 3),
            rgb[-strip:, -strip:].reshape(-1, 3),
        ],
        axis=0,
    )
    bg = corners.mean(axis=0)
    dist = np.linalg.norm(rgb - bg[None, None, :], axis=2)
    thr_lo, thr_hi = 0.08, 0.22
    alpha = np.clip((dist - thr_lo) / max(thr_hi - thr_lo, 1e-6), 0, 1)
    alpha = np.asarray(
        Image.fromarray((alpha * 255).astype(np.uint8)).filter(
            ImageFilter.GaussianBlur(radius=1.5)
        ),
        dtype=np.float64,
    ) / 255.0
    try:
        from scipy import ndimage as ndi

        lab, n = ndi.label(alpha > 0.25)
        if n > 0:
            counts = np.bincount(lab.ravel())
            counts[0] = 0
            keep = int(counts.argmax())
            alpha = np.where(lab == keep, alpha, 0.0)
    except Exception:
        pass
    return rgb, alpha.astype(np.float64), "corner_chroma"


def _distance_depth(mask) -> Any:
    import numpy as np

    try:
        from scipy import ndimage

        dist = ndimage.distance_transform_edt(mask).astype(np.float64)
    except Exception:
        # Pure-python BFS distance (slower; keeps path importable without scipy)
        h, w = mask.shape
        dist = np.zeros((h, w), dtype=np.float64)
        from collections import deque

        q: deque[tuple[int, int]] = deque()
        for i in range(h):
            for j in range(w):
                if not mask[i, j]:
                    continue
                edge = (
                    i == 0
                    or j == 0
                    or i == h - 1
                    or j == w - 1
                    or not mask[i - 1, j]
                    or not mask[i + 1, j]
                    or not mask[i, j - 1]
                    or not mask[i, j + 1]
                )
                if edge:
                    dist[i, j] = 0.0
                    q.append((i, j))
                else:
                    dist[i, j] = -1.0
        while q:
            i, j = q.popleft()
            for di, dj in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                ni, nj = i + di, j + dj
                if 0 <= ni < h and 0 <= nj < w and mask[ni, nj] and dist[ni, nj] < 0:
                    dist[ni, nj] = dist[i, j] + 1.0
                    q.append((ni, nj))
        dist = np.where(mask, np.maximum(dist, 0.0), 0.0)

    m = float(dist.max()) if dist.size else 0.0
    if m > 0:
        dist = dist / m
    return dist
