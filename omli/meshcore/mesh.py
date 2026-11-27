"""General triangle mesh container and operations.

Deliberately stdlib-only (no numpy), matching omli.procveg, so the module stays
dependency-light and importable anywhere in the repo.

Winding convention: counter-clockwise front faces, right-handed space. Everything in
this package assumes that until ``omli.meshcore.convert`` maps it onto a target engine.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

Vec3 = tuple[float, float, float]
Vec2 = tuple[float, float]
Mat4 = tuple[
    float, float, float, float,
    float, float, float, float,
    float, float, float, float,
    float, float, float, float,
]

IDENTITY: Mat4 = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
)


@dataclass
class Submesh:
    """A contiguous run of triangles sharing one material.

    ``start`` and ``count`` are in triangles, not indices — callers get this wrong
    constantly when they are in indices.
    """

    name: str = "default"
    material: str = "default"
    start: int = 0
    count: int = 0


Vec4 = tuple[float, float, float, float]


@dataclass
class MeshData:
    """Indexed triangle mesh.

    ``attributes`` holds arbitrary per-vertex scalars (wind weight, mask, AO...) so
    domain packages can carry their own data without subclassing.

    ``colors`` is optional per-vertex RGBA in 0..1 (glTF COLOR_0 / Blender vertex color).
    """

    positions: list[Vec3] = field(default_factory=list)
    normals: list[Vec3] = field(default_factory=list)
    uvs: list[Vec2] = field(default_factory=list)
    colors: list[Vec4] = field(default_factory=list)
    indices: list[int] = field(default_factory=list)
    attributes: dict[str, list[float]] = field(default_factory=dict)
    submeshes: list[Submesh] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    # -- queries ---------------------------------------------------------------

    def vertex_count(self) -> int:
        return len(self.positions)

    def triangle_count(self) -> int:
        return len(self.indices) // 3

    def bounds(self) -> tuple[Vec3, Vec3]:
        """Axis-aligned (min, max). Empty mesh returns zeros rather than raising."""
        if not self.positions:
            return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
        xs, ys, zs = zip(*self.positions)
        return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))

    def size(self) -> Vec3:
        lo, hi = self.bounds()
        return (hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])

    def validate(self) -> None:
        """Raise if the mesh is structurally malformed.

        Cheap to call and catches the errors that otherwise surface as a silently
        corrupt export three tools downstream.
        """
        n = len(self.positions)
        if self.normals and len(self.normals) != n:
            raise ValueError(f"normals length {len(self.normals)} != vertices {n}")
        if self.uvs and len(self.uvs) != n:
            raise ValueError(f"uvs length {len(self.uvs)} != vertices {n}")
        if self.colors and len(self.colors) != n:
            raise ValueError(f"colors length {len(self.colors)} != vertices {n}")
        for key, values in self.attributes.items():
            if len(values) != n:
                raise ValueError(f"attribute {key!r} length {len(values)} != vertices {n}")
        if len(self.indices) % 3:
            raise ValueError(f"indices length {len(self.indices)} is not a multiple of 3")
        for i in self.indices:
            if not 0 <= i < n:
                raise ValueError(f"index {i} out of range for {n} vertices")
        tris = self.triangle_count()
        for sm in self.submeshes:
            if sm.start < 0 or sm.start + sm.count > tris:
                raise ValueError(f"submesh {sm.name!r} range exceeds {tris} triangles")

    # -- construction ----------------------------------------------------------

    def add_vertex(
        self,
        p: Vec3,
        n: Vec3 | None = None,
        uv: Vec2 | None = None,
        color: Vec4 | None = None,
        **attrs: float,
    ) -> int:
        idx = len(self.positions)
        self.positions.append(p)
        if n is not None:
            self.normals.append(n)
        if uv is not None:
            self.uvs.append(uv)
        if color is not None:
            self.colors.append(color)
        for key, value in attrs.items():
            self.attributes.setdefault(key, []).append(float(value))
        return idx

    def add_triangle(self, a: int, b: int, c: int) -> None:
        self.indices.extend((a, b, c))

    def add_quad(self, a: int, b: int, c: int, d: int) -> None:
        """Corners in order (BL, BR, TR, TL); emits two CCW triangles."""
        self.indices.extend((a, b, c, a, c, d))


# -- matrix helpers ------------------------------------------------------------


def mat_multiply(a: Mat4, b: Mat4) -> Mat4:
    out = [0.0] * 16
    for r in range(4):
        for c in range(4):
            out[r * 4 + c] = sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4))
    return tuple(out)  # type: ignore[return-value]


def mat_translate(x: float, y: float, z: float) -> Mat4:
    return (
        1.0, 0.0, 0.0, x,
        0.0, 1.0, 0.0, y,
        0.0, 0.0, 1.0, z,
        0.0, 0.0, 0.0, 1.0,
    )


def mat_scale(x: float, y: float = None, z: float = None) -> Mat4:  # type: ignore[assignment]
    if y is None:
        y = x
    if z is None:
        z = x
    return (
        x, 0.0, 0.0, 0.0,
        0.0, y, 0.0, 0.0,
        0.0, 0.0, z, 0.0,
        0.0, 0.0, 0.0, 1.0,
    )


def mat_rotate(axis: str, degrees: float) -> Mat4:
    r = math.radians(degrees)
    c, s = math.cos(r), math.sin(r)
    if axis == "x":
        return (1, 0, 0, 0, 0, c, -s, 0, 0, s, c, 0, 0, 0, 0, 1)
    if axis == "y":
        return (c, 0, s, 0, 0, 1, 0, 0, -s, 0, c, 0, 0, 0, 0, 1)
    if axis == "z":
        return (c, -s, 0, 0, s, c, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
    raise ValueError(f"axis must be x|y|z, got {axis!r}")


def mat_determinant3(m: Mat4) -> float:
    """Determinant of the upper-left 3x3.

    Negative means the transform mirrors, which flips face orientation — callers must
    reverse winding to keep normals pointing outward.
    """
    return (
        m[0] * (m[5] * m[10] - m[6] * m[9])
        - m[1] * (m[4] * m[10] - m[6] * m[8])
        + m[2] * (m[4] * m[9] - m[5] * m[8])
    )


def _apply_point(m: Mat4, p: Vec3) -> Vec3:
    x, y, z = p
    return (
        m[0] * x + m[1] * y + m[2] * z + m[3],
        m[4] * x + m[5] * y + m[6] * z + m[7],
        m[8] * x + m[9] * y + m[10] * z + m[11],
    )


def _apply_direction(m: Mat4, v: Vec3) -> Vec3:
    x, y, z = v
    return (
        m[0] * x + m[1] * y + m[2] * z,
        m[4] * x + m[5] * y + m[6] * z,
        m[8] * x + m[9] * y + m[10] * z,
    )


def normalize(v: Vec3) -> Vec3:
    x, y, z = v
    length = math.sqrt(x * x + y * y + z * z)
    if length < 1e-12:
        return (0.0, 0.0, 1.0)
    return (x / length, y / length, z / length)


# -- operations ----------------------------------------------------------------


def transform(mesh: MeshData, matrix: Mat4, *, fix_winding: bool = True) -> MeshData:
    """Return a transformed copy.

    Normals use the same matrix rather than the inverse-transpose: correct for the
    rigid + uniform-scale + mirror transforms this package produces, and re-normalised
    afterwards. Non-uniform scale would need the inverse-transpose; assert-free here
    because convert.py never emits one.
    """
    out = MeshData(
        positions=[_apply_point(matrix, p) for p in mesh.positions],
        normals=[normalize(_apply_direction(matrix, n)) for n in mesh.normals],
        uvs=list(mesh.uvs),
        colors=list(mesh.colors),
        indices=list(mesh.indices),
        attributes={k: list(v) for k, v in mesh.attributes.items()},
        submeshes=[Submesh(s.name, s.material, s.start, s.count) for s in mesh.submeshes],
        meta=dict(mesh.meta),
    )
    if fix_winding and mat_determinant3(matrix) < 0:
        flip_winding(out)
    return out


def flip_winding(mesh: MeshData) -> None:
    """Reverse triangle orientation in place (b <-> c)."""
    idx = mesh.indices
    for i in range(0, len(idx), 3):
        idx[i + 1], idx[i + 2] = idx[i + 2], idx[i + 1]


def merge(meshes: Sequence[MeshData], *, keep_submeshes: bool = True) -> MeshData:
    """Concatenate meshes, re-basing indices and submesh ranges.

    Attribute sets are unioned; a mesh missing an attribute another mesh has is padded
    with 0.0 so per-vertex arrays stay aligned with positions.
    """
    out = MeshData()
    all_keys: set[str] = set()
    for m in meshes:
        all_keys.update(m.attributes)

    for m in meshes:
        base_vertex = len(out.positions)
        base_tri = out.triangle_count()

        out.positions.extend(m.positions)
        out.normals.extend(m.normals)
        out.uvs.extend(m.uvs)
        if m.colors:
            out.colors.extend(m.colors)
        elif out.colors:
            # Pad missing colors so arrays stay aligned if any prior mesh had them.
            out.colors.extend([(0.8, 0.8, 0.8, 1.0)] * m.vertex_count())
        out.indices.extend(i + base_vertex for i in m.indices)

        for key in all_keys:
            src = m.attributes.get(key)
            values = src if src is not None else [0.0] * m.vertex_count()
            out.attributes.setdefault(key, []).extend(values)

        if keep_submeshes:
            if m.submeshes:
                for sm in m.submeshes:
                    out.submeshes.append(
                        Submesh(sm.name, sm.material, base_tri + sm.start, sm.count)
                    )
            else:
                out.submeshes.append(
                    Submesh(
                        m.meta.get("name", "mesh"),
                        m.meta.get("material", "default"),
                        base_tri,
                        m.triangle_count(),
                    )
                )
    return out


def recompute_normals(mesh: MeshData) -> None:
    """Area-weighted smooth vertex normals, in place.

    Cross-product magnitude is left un-normalised on purpose so larger triangles
    contribute proportionally — normalising per-face biases toward slivers.
    """
    accum: list[list[float]] = [[0.0, 0.0, 0.0] for _ in mesh.positions]
    idx = mesh.indices
    for i in range(0, len(idx), 3):
        ia, ib, ic = idx[i], idx[i + 1], idx[i + 2]
        ax, ay, az = mesh.positions[ia]
        bx, by, bz = mesh.positions[ib]
        cx, cy, cz = mesh.positions[ic]
        ux, uy, uz = bx - ax, by - ay, bz - az
        vx, vy, vz = cx - ax, cy - ay, cz - az
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        for j in (ia, ib, ic):
            accum[j][0] += nx
            accum[j][1] += ny
            accum[j][2] += nz
    mesh.normals = [normalize((a[0], a[1], a[2])) for a in accum]


def center(mesh: MeshData, *, on_floor: bool = False) -> MeshData:
    """Center on the origin. ``on_floor`` puts the min Z at 0 instead of centering it."""
    lo, hi = mesh.bounds()
    dx = -(lo[0] + hi[0]) / 2.0
    dy = -(lo[1] + hi[1]) / 2.0
    dz = -lo[2] if on_floor else -(lo[2] + hi[2]) / 2.0
    return transform(mesh, mat_translate(dx, dy, dz))


def scale_to_height(mesh: MeshData, height: float, *, axis: int = 2) -> MeshData:
    """Uniformly scale so the mesh measures ``height`` along ``axis`` (default Z)."""
    current = mesh.size()[axis]
    if current < 1e-9:
        return transform(mesh, IDENTITY)
    factor = height / current
    return transform(mesh, mat_scale(factor))


def iter_triangles(mesh: MeshData) -> Iterable[tuple[int, int, int]]:
    idx = mesh.indices
    for i in range(0, len(idx), 3):
        yield idx[i], idx[i + 1], idx[i + 2]
