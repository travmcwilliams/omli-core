"""Wavefront OBJ + MTL export.

OBJ carries no axis or unit convention in the format itself, so the importing tool
assumes whatever it likes. That makes the ``target`` argument meaningful here: the
geometry is baked into the chosen engine's space before writing.

Prefer glTF (``omli.meshcore.export_gltf``) when the target supports it — OBJ has no
scene graph, no skinning, and no unit metadata.
"""
from __future__ import annotations

from pathlib import Path

from omli.meshcore.convert import TARGETS, to_target
from omli.meshcore.mesh import MeshData, Submesh


def write_obj(
    mesh: MeshData,
    path: str | Path,
    *,
    target: str = "blender",
    yaw_deg: float = 0.0,
    write_mtl: bool = True,
    object_name: str = "",
) -> Path:
    """Write ``mesh`` (authoring space) as OBJ baked into ``target`` space."""
    mesh.validate()
    if target not in TARGETS:
        raise KeyError(f"unknown target {target!r}; have {sorted(TARGETS)}")

    out = to_target(mesh, target, yaw_deg=yaw_deg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = object_name or str(out.meta.get("name") or "mesh")

    t = TARGETS[target]
    lines = [
        f"# omli.meshcore -> {t.label}",
        f"# {t.up}-up, {t.handedness}-handed, {t.unit}",
        f"# vertices={out.vertex_count()} triangles={out.triangle_count()}",
    ]

    materials = _materials(out)
    mtl_path = path.with_suffix(".mtl")
    if write_mtl and materials:
        lines.append(f"mtllib {mtl_path.name}")

    lines.append(f"o {name}")
    for x, y, z in out.positions:
        lines.append(f"v {x:.6f} {y:.6f} {z:.6f}")
    for u, v in out.uvs:
        lines.append(f"vt {u:.6f} {v:.6f}")
    for x, y, z in out.normals:
        lines.append(f"vn {x:.6f} {y:.6f} {z:.6f}")

    has_uv = bool(out.uvs)
    has_n = bool(out.normals)
    idx = out.indices

    for sm in _submeshes(out):
        lines.append(f"g {sm.name}")
        if materials:
            lines.append(f"usemtl {sm.material}")
        for tri in range(sm.start, sm.start + sm.count):
            a, b, c = idx[tri * 3] + 1, idx[tri * 3 + 1] + 1, idx[tri * 3 + 2] + 1
            lines.append(f"f {_ref(a, has_uv, has_n)} {_ref(b, has_uv, has_n)} "
                         f"{_ref(c, has_uv, has_n)}")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if write_mtl and materials:
        _write_mtl(mtl_path, materials)
    return path


def _ref(i: int, has_uv: bool, has_n: bool) -> str:
    """OBJ face reference. Indices are 1-based; missing channels are left empty."""
    if has_uv and has_n:
        return f"{i}/{i}/{i}"
    if has_n:
        return f"{i}//{i}"
    if has_uv:
        return f"{i}/{i}"
    return str(i)


def _submeshes(mesh: MeshData) -> list[Submesh]:
    if mesh.submeshes:
        return mesh.submeshes
    return [Submesh("mesh", "default", 0, mesh.triangle_count())]


def _materials(mesh: MeshData) -> list[str]:
    seen: list[str] = []
    for sm in _submeshes(mesh):
        if sm.material not in seen:
            seen.append(sm.material)
    return seen


def _write_mtl(path: Path, materials: list[str]) -> Path:
    lines = ["# omli.meshcore materials"]
    for name in materials:
        lines += [
            f"newmtl {name}",
            "Kd 0.800000 0.800000 0.800000",
            "Ks 0.000000 0.000000 0.000000",
            "d 1.000000",
            "illum 2",
            "",
        ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
