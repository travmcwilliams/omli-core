"""Multi-view visual hull → solid textured mesh (local CPU, scanner-style).

Carves a voxel volume from front / side / back (+ optional extra yaw views)
silhouettes, extracts an isosurface (marching cubes when skimage is present),
and paints from the photos. This is the local open technique closest to
"many angles like a scanner" without COLMAP/GPU feed-forward models.

Not Meshy-class limb topology — but **volumetric** (passes thinness gate)
unlike ``depth_relief``.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Optional, Sequence

from omli.meshcore.mesh import MeshData, Submesh, recompute_normals
from omli.meshlab.multiview import (
    _align_mask_vertical,
    _align_rgb_vertical,
    _load_view,
    _mask_centroid_row,
    _sample_rgba,
)


def visual_hull_to_mesh(
    front_path: str | Path,
    *,
    side_path: str | Path | None = None,
    back_path: str | Path | None = None,
    side_right_path: str | Path | None = None,
    extra_views: Sequence[tuple[str | Path, float]] | None = None,
    max_side: int = 256,
    grid_xy: int = 56,
    grid_z: int = 112,
    target_height_m: float = 1.80,
    use_rembg: bool = True,
    isolevel: float = 0.5,
) -> MeshData:
    """Build a solid body from multi-angle silhouettes (visual hull).

    ``extra_views``: sequence of ``(image_path, yaw_deg)`` where yaw 0=front,
    90=subject's right side, 180=back, 270=left (standard orbit convention).
    """
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("visual_hull requires numpy + pillow") from exc

    front_path = Path(front_path)
    if not front_path.is_file():
        raise FileNotFoundError(str(front_path))

    max_side = max(64, min(int(max_side), 768))
    grid_xy = max(24, min(int(grid_xy), 128))
    grid_z = max(32, min(int(grid_z), 256))
    target_height_m = float(max(0.2, min(target_height_m, 10.0)))

    front_rgb, front_a, matte_f = _load_view(front_path, max_side, use_rembg)
    views: list[dict[str, Any]] = [
        {"yaw": 0.0, "rgb": front_rgb, "a": front_a, "matte": matte_f, "tag": "front"}
    ]

    def _add(path: Path | None, yaw: float, tag: str) -> None:
        if path is None or not Path(path).is_file():
            return
        rgb, a, m = _load_view(Path(path), max_side, use_rembg)
        a = _align_mask_vertical(a, front_a)
        rgb = _align_rgb_vertical(rgb, a, front_a)
        views.append({"yaw": float(yaw), "rgb": rgb, "a": a, "matte": m, "tag": tag})

    _add(Path(side_path) if side_path else None, 270.0, "side_left")  # left side
    _add(Path(side_right_path) if side_right_path else None, 90.0, "side_right")
    _add(Path(back_path) if back_path else None, 180.0, "back")

    if extra_views:
        for item in extra_views:
            p, yaw = item[0], float(item[1])
            _add(Path(p), yaw, f"yaw_{int(yaw)}")

    if len(views) < 2:
        raise ValueError(
            "visual_hull needs at least front + one other angle "
            "(side or back). Stage a turnaround first."
        )

    # Subject vertical span from front mask
    mask_f = front_a > 0.25
    ys, xs = np.where(mask_f)
    if ys.size == 0:
        raise ValueError("front matte empty — cannot build visual hull")
    r0, r1 = int(ys.min()), int(ys.max())
    c0, c1 = int(xs.min()), int(xs.max())
    span_z = max(r1 - r0, 1)
    span_x = max(c1 - c0, 1)
    # World half-width from front silhouette; half-depth from side if present
    half_w_m = 0.5 * target_height_m * (span_x / span_z)
    half_w_m = float(max(0.12, min(half_w_m, 0.55)))
    half_d_m = half_w_m * 0.42
    for v in views:
        if abs(v["yaw"] - 90.0) < 20 or abs(v["yaw"] - 270.0) < 20:
            ma = v["a"] > 0.25
            yys, xxs = np.where(ma)
            if xxs.size:
                s = max(int(xxs.max() - xxs.min()), 1)
                # side plate width ≈ anteroposterior extent
                half_d_m = 0.5 * target_height_m * (s / max(span_z, 1))
                half_d_m = float(max(0.08, min(half_d_m, 0.45)))
                break

    # Voxel centers (vectorized carve)
    nx = ny = grid_xy
    nz = grid_z
    xs_w = np.linspace(-half_w_m, half_w_m, nx, dtype=np.float64)
    ys_w = np.linspace(-half_d_m, half_d_m, ny, dtype=np.float64)
    zs_w = np.linspace(0.0, target_height_m, nz, dtype=np.float64)
    xx, yy, zz = np.meshgrid(xs_w, ys_w, zs_w, indexing="ij")  # (nx,ny,nz)
    # occupancy volume as (nz, ny, nx) for marching_cubes
    occ = np.ones((nz, ny, nx), dtype=np.float32)
    span_h = max(target_height_m, 1e-9)

    for v in views:
        yaw = math.radians(v["yaw"])
        ca, sa = math.cos(yaw), math.sin(yaw)
        a = v["a"]
        h_i, w_i = a.shape
        # plane coordinate (horizontal on silhouette)
        u_world = xx * ca + yy * sa  # (nx,ny,nz)
        u_norm = 0.5 + u_world / max(2.0 * half_w_m, 1e-6)
        v_norm = 1.0 - (zz / span_h)
        row = r0 + v_norm * (r1 - r0)
        col = u_norm * (w_i - 1)
        ri = np.clip(np.rint(row).astype(np.int32), 0, h_i - 1)
        ci = np.rint(col).astype(np.int32)
        inside_u = (ci >= 0) & (ci < w_i)
        ci_safe = np.clip(ci, 0, w_i - 1)
        # sample alpha at (ri, ci) — shapes (nx,ny,nz)
        alpha_s = a[ri, ci_safe]
        keep = inside_u & (alpha_s >= 0.25)
        # transpose to (nz,ny,nx)
        keep_v = np.transpose(keep, (2, 1, 0))
        occ *= keep_v.astype(np.float32)

    if not bool(occ.any()):
        raise ValueError("visual hull empty — silhouettes disagree or mattes failed")

    # Light morphology fill
    try:
        from scipy import ndimage as ndi

        occ_b = occ > 0.5
        occ_b = ndi.binary_closing(occ_b, iterations=1)
        occ_b = ndi.binary_fill_holes(occ_b)
        # keep largest CC
        lab, nlab = ndi.label(occ_b)
        if nlab > 0:
            counts = np.bincount(lab.ravel())
            counts[0] = 0
            keep = int(counts.argmax())
            occ = (lab == keep).astype(np.float32)
        else:
            occ = occ_b.astype(np.float32)
    except Exception:
        pass

    verts, faces = _isosurface(occ, xs_w, ys_w, zs_w, isolevel=isolevel)
    if len(faces) == 0:
        raise ValueError("isosurface produced no faces")

    mesh = MeshData()
    # Color + UV from nearest view
    for x, y, z in verts:
        # prefer front for -Y hemisphere
        if y <= 0:
            rgb_s, a_s = front_rgb, front_a
            u = 0.5 + x / max(2.0 * half_w_m, 1e-6)
        else:
            back_v = next((vv for vv in views if abs(vv["yaw"] - 180.0) < 1), None)
            if back_v is not None:
                rgb_s, a_s = back_v["rgb"], back_v["a"]
                u = 0.5 - x / max(2.0 * half_w_m, 1e-6)
            else:
                rgb_s, a_s = front_rgb, front_a
                u = 0.5 + x / max(2.0 * half_w_m, 1e-6)
        vv = float(np.clip(z / max(target_height_m, 1e-9), 0.0, 1.0))
        col = _sample_rgba(rgb_s, a_s, float(np.clip(u, 0.0, 1.0)), vv)
        mesh.add_vertex((float(x), float(y), float(z)), uv=(float(np.clip(u, 0, 1)), vv), color=col)

    for a, b, c in faces:
        mesh.add_triangle(int(a), int(b), int(c))

    # Feet on Z=0, height normalize
    lo, _hi = mesh.bounds()
    dz = -lo[2]
    mesh.positions = [(p[0], p[1], p[2] + dz) for p in mesh.positions]
    size = mesh.size()
    h_now = max(size[2], 1e-6)
    s = target_height_m / h_now
    if abs(s - 1.0) > 1e-3:
        mesh.positions = [(p[0] * s, p[1] * s, p[2] * s) for p in mesh.positions]
        lo, _ = mesh.bounds()
        mesh.positions = [(p[0], p[1], p[2] - lo[2]) for p in mesh.positions]

    recompute_normals(mesh)
    mesh.submeshes = [Submesh("body", "photo", 0, mesh.triangle_count())]
    mesh.meta = {
        "name": front_path.stem,
        "method": "visual_hull",
        "source_front": str(front_path.resolve()),
        "source_side": str(Path(side_path).resolve()) if side_path else None,
        "source_back": str(Path(back_path).resolve()) if back_path else None,
        "source_side_right": str(Path(side_right_path).resolve()) if side_right_path else None,
        "view_count": len(views),
        "views": [{"tag": v["tag"], "yaw": v["yaw"], "matte": v["matte"]} for v in views],
        "grid": [nx, ny, nz],
        "half_w_m": half_w_m,
        "half_d_m": half_d_m,
        "vertex_count": mesh.vertex_count(),
        "triangle_count": mesh.triangle_count(),
        "target_height_m": target_height_m,
    }
    return mesh


def load_orbit_extra_views(
    orbit_dir: str | Path,
    *,
    skip_yaws: set[float] | None = None,
) -> list[tuple[Path, float]]:
    """Load ``orbit_yNNN_*.jpg`` files as (path, yaw_deg) for visual hull."""
    import re

    root = Path(orbit_dir)
    if not root.is_dir():
        return []
    skip = skip_yaws or {0.0, 90.0, 180.0, 270.0}
    out: list[tuple[Path, float]] = []
    pat = re.compile(r"orbit_y(\d{3})", re.I)
    for p in sorted(root.glob("orbit_y*.jpg")) + sorted(root.glob("orbit_y*.png")):
        m = pat.search(p.name)
        if not m:
            continue
        yaw = float(int(m.group(1)))
        if any(abs(yaw - s) < 1 for s in skip):
            continue
        out.append((p, yaw))
    return out


def _isosurface(occ, xs_w, ys_w, zs_w, *, isolevel: float):
    """Return (verts Nx3, faces Mx3) in world metres."""
    import numpy as np

    try:
        from skimage import measure

        # skimage expects spacing along (z,y,x) matching volume axes
        vol = occ  # (nz, ny, nx)
        spacing = (
            float(zs_w[1] - zs_w[0]) if len(zs_w) > 1 else 1.0,
            float(ys_w[1] - ys_w[0]) if len(ys_w) > 1 else 1.0,
            float(xs_w[1] - xs_w[0]) if len(xs_w) > 1 else 1.0,
        )
        verts, faces, _normals, _vals = measure.marching_cubes(
            vol, level=isolevel, spacing=spacing
        )
        # verts in (z,y,x) index space * spacing — origin at volume corner
        # shift to world: z starts at zs_w[0], etc.
        verts_w = np.empty_like(verts)
        verts_w[:, 0] = verts[:, 2] + float(xs_w[0])  # x
        verts_w[:, 1] = verts[:, 1] + float(ys_w[0])  # y
        verts_w[:, 2] = verts[:, 0] + float(zs_w[0])  # z
        # skimage winding may need flip for outward normals
        faces_out = faces[:, ::-1].copy()
        return verts_w.tolist(), faces_out.tolist()
    except Exception:
        return _greedy_surface(occ, xs_w, ys_w, zs_w)


def _greedy_surface(occ, xs_w, ys_w, zs_w):
    """Fallback: exposed voxel faces (no skimage)."""
    import numpy as np

    nz, ny, nx = occ.shape
    solid = occ > 0.5
    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    vmap: dict[tuple[int, int, int, int], int] = {}

    def vid(ix, iy, iz, corner: int) -> int:
        key = (ix, iy, iz, corner)
        if key in vmap:
            return vmap[key]
        # corner offsets 0..7
        dx = 0 if corner in (0, 3, 4, 7) else 1
        dy = 0 if corner in (0, 1, 4, 5) else 1
        dz = 0 if corner < 4 else 1
        x = float(xs_w[min(ix + dx, nx - 1)] if nx > 1 else xs_w[0])
        y = float(ys_w[min(iy + dy, ny - 1)] if ny > 1 else ys_w[0])
        z = float(zs_w[min(iz + dz, nz - 1)] if nz > 1 else zs_w[0])
        # better: cell corners at midpoints between samples
        if nx > 1:
            x = float(xs_w[0] + (ix + dx) * (xs_w[-1] - xs_w[0]) / max(nx - 1, 1))
        if ny > 1:
            y = float(ys_w[0] + (iy + dy) * (ys_w[-1] - ys_w[0]) / max(ny - 1, 1))
        if nz > 1:
            z = float(zs_w[0] + (iz + dz) * (zs_w[-1] - zs_w[0]) / max(nz - 1, 1))
        idx = len(verts)
        verts.append((x, y, z))
        vmap[key] = idx
        return idx

    # For each solid cell, emit faces where neighbor empty
    # Using corner indices: bottom face z=iz: 0,1,2,3
    neigh = [
        ((1, 0, 0), (1, 2, 6, 5)),  # +x
        ((-1, 0, 0), (0, 4, 7, 3)),
        ((0, 1, 0), (1, 5, 6, 2)),
        ((0, -1, 0), (0, 3, 7, 4)),
        ((0, 0, 1), (4, 5, 6, 7)),
        ((0, 0, -1), (0, 1, 2, 3)),
    ]
    for iz in range(nz):
        for iy in range(ny):
            for ix in range(nx):
                if not solid[iz, iy, ix]:
                    continue
                for (dx, dy, dz), corners in neigh:
                    nix, niy, niz = ix + dx, iy + dy, iz + dz
                    empty = (
                        nix < 0
                        or niy < 0
                        or niz < 0
                        or nix >= nx
                        or niy >= ny
                        or niz >= nz
                        or not solid[niz, niy, nix]
                    )
                    if not empty:
                        continue
                    c0, c1, c2, c3 = corners
                    i0 = vid(ix, iy, iz, c0)
                    i1 = vid(ix, iy, iz, c1)
                    i2 = vid(ix, iy, iz, c2)
                    i3 = vid(ix, iy, iz, c3)
                    faces.append((i0, i1, i2))
                    faces.append((i0, i2, i3))
    return verts, faces
