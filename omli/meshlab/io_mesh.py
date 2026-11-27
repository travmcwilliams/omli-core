"""Load external OBJ/PLY into MeshData for quality gates + optional GLB re-export."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from omli.meshcore.mesh import MeshData, Submesh, recompute_normals


def load_mesh_file(path: str | Path) -> MeshData:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    suf = path.suffix.lower()
    if suf == ".obj":
        return load_obj(path)
    if suf == ".ply":
        return load_ply(path)
    if suf in (".glb", ".gltf"):
        raise ValueError(
            "GLB import for quality re-export not implemented — prefer OBJ/PLY from runners"
        )
    raise ValueError(f"unsupported mesh format: {suf}")


def load_obj(path: Path) -> MeshData:
    mesh = MeshData()
    positions: list[tuple[float, float, float]] = []
    colors: list[tuple[float, float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            tag = parts[0]
            if tag == "v" and len(parts) >= 4:
                x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
                positions.append((x, y, z))
                if len(parts) >= 7:
                    colors.append(
                        (
                            float(parts[4]),
                            float(parts[5]),
                            float(parts[6]),
                            1.0,
                        )
                    )
                else:
                    colors.append((0.7, 0.7, 0.7, 1.0))
            elif tag == "f" and len(parts) >= 4:
                idxs = []
                for p in parts[1:]:
                    # v / v/vt / v/vt/vn / v//vn
                    vi = int(p.split("/")[0])
                    if vi < 0:
                        vi = len(positions) + vi + 1
                    idxs.append(vi - 1)
                for i in range(1, len(idxs) - 1):
                    faces.append((idxs[0], idxs[i], idxs[i + 1]))
    if not positions or not faces:
        raise ValueError(f"empty OBJ: {path}")
    for i, p in enumerate(positions):
        c = colors[i] if i < len(colors) else (0.7, 0.7, 0.7, 1.0)
        mesh.add_vertex(p, color=c)
    for a, b, c in faces:
        if 0 <= a < len(positions) and 0 <= b < len(positions) and 0 <= c < len(positions):
            mesh.add_triangle(a, b, c)
    recompute_normals(mesh)
    mesh.submeshes = [Submesh("body", "imported", 0, mesh.triangle_count())]
    mesh.meta = {"source_file": str(path.resolve()), "format": "obj"}
    return mesh


def load_ply(path: Path) -> MeshData:
    """Minimal ASCII/binary-little-endian PLY reader (vertex xyz [+rgb], face list)."""
    import struct

    with open(path, "rb") as fh:
        header_lines: list[str] = []
        while True:
            raw = fh.readline()
            if not raw:
                raise ValueError("truncated PLY header")
            line = raw.decode("ascii", errors="replace").strip()
            header_lines.append(line)
            if line == "end_header":
                break
        header = "\n".join(header_lines)
        if "format ascii" in header:
            rest = fh.read().decode("utf-8", errors="replace")
            return _parse_ply_ascii(header, rest, path)
        if "format binary_little_endian" in header:
            return _parse_ply_binary(header, fh.read(), path, endian="<")
        if "format binary_big_endian" in header:
            return _parse_ply_binary(header, fh.read(), path, endian=">")
        raise ValueError(f"unsupported PLY format in {path}")


def _header_props(header: str) -> tuple[int, int, list[str], list[str]]:
    n_v = n_f = 0
    vprops: list[str] = []
    fprops: list[str] = []
    section = None
    for line in header.splitlines():
        if line.startswith("element vertex"):
            n_v = int(line.split()[-1])
            section = "v"
            vprops = []
        elif line.startswith("element face"):
            n_f = int(line.split()[-1])
            section = "f"
            fprops = []
        elif line.startswith("property") and section == "v":
            vprops.append(line)
        elif line.startswith("property") and section == "f":
            fprops.append(line)
    return n_v, n_f, vprops, fprops


def _parse_ply_ascii(header: str, body: str, path: Path) -> MeshData:
    n_v, n_f, vprops, _fprops = _header_props(header)
    has_rgb = any("red" in p for p in vprops)
    lines = [ln for ln in body.splitlines() if ln.strip()]
    mesh = MeshData()
    i = 0
    for _ in range(n_v):
        parts = lines[i].split()
        i += 1
        x, y, z = float(parts[0]), float(parts[1]), float(parts[2])
        if has_rgb and len(parts) >= 6:
            r, g, b = float(parts[3]) / 255.0, float(parts[4]) / 255.0, float(parts[5]) / 255.0
            col = (r, g, b, 1.0)
        else:
            col = (0.65, 0.65, 0.68, 1.0)
        mesh.add_vertex((x, y, z), color=col)
    for _ in range(n_f):
        parts = lines[i].split()
        i += 1
        n = int(parts[0])
        idxs = [int(parts[j + 1]) for j in range(n)]
        for t in range(1, n - 1):
            mesh.add_triangle(idxs[0], idxs[t], idxs[t + 1])
    recompute_normals(mesh)
    mesh.submeshes = [Submesh("body", "imported", 0, mesh.triangle_count())]
    mesh.meta = {"source_file": str(path.resolve()), "format": "ply_ascii"}
    return mesh


def _parse_ply_binary(header: str, data: bytes, path: Path, *, endian: str) -> MeshData:
    import struct

    n_v, n_f, vprops, fprops = _header_props(header)
    # map property types
    type_map = {
        "float": "f",
        "float32": "f",
        "double": "d",
        "float64": "d",
        "uchar": "B",
        "uint8": "B",
        "char": "b",
        "int": "i",
        "int32": "i",
        "uint": "I",
        "uint32": "I",
        "short": "h",
        "ushort": "H",
    }
    v_fmt_parts = []
    v_names = []
    for p in vprops:
        bits = p.split()
        if bits[1] == "list":
            raise ValueError("list vertex properties not supported")
        v_fmt_parts.append(type_map.get(bits[1], "f"))
        v_names.append(bits[2])
    v_fmt = endian + "".join(v_fmt_parts)
    v_size = struct.calcsize(v_fmt)

    mesh = MeshData()
    off = 0
    for _ in range(n_v):
        vals = struct.unpack_from(v_fmt, data, off)
        off += v_size
        named = dict(zip(v_names, vals))
        x, y, z = float(named["x"]), float(named["y"]), float(named["z"])
        if "red" in named:
            col = (
                float(named["red"]) / 255.0,
                float(named.get("green", 0)) / 255.0,
                float(named.get("blue", 0)) / 255.0,
                1.0,
            )
        else:
            col = (0.65, 0.65, 0.68, 1.0)
        mesh.add_vertex((x, y, z), color=col)

    # face: typically property list uchar int vertex_indices
    for _ in range(n_f):
        n = struct.unpack_from(endian + "B", data, off)[0]
        off += 1
        idxs = struct.unpack_from(endian + ("i" * n), data, off)
        off += 4 * n
        for t in range(1, n - 1):
            mesh.add_triangle(int(idxs[0]), int(idxs[t]), int(idxs[t + 1]))

    recompute_normals(mesh)
    mesh.submeshes = [Submesh("body", "imported", 0, mesh.triangle_count())]
    mesh.meta = {"source_file": str(path.resolve()), "format": "ply_binary"}
    return mesh


def normalize_standing_height(mesh: MeshData, target_height_m: float = 1.80) -> MeshData:
    """Orient tallest axis to Z, scale to target height, plant feet on Z=0.

    External tools (TripoSR, COLMAP) disagree on up-axis; pick the longest AABB
    edge as height so thinness gates stay meaningful.
    """
    lo, hi = mesh.bounds()
    extents = [hi[i] - lo[i] for i in range(3)]
    up = max(range(3), key=lambda i: extents[i])
    # permute so up → Z
    if up == 0:
        mesh.positions = [(p[1], p[2], p[0]) for p in mesh.positions]
    elif up == 1:
        mesh.positions = [(p[0], p[2], p[1]) for p in mesh.positions]
    lo, hi = mesh.bounds()
    h = max(hi[2] - lo[2], 1e-6)
    s = float(target_height_m) / h
    mesh.positions = [(p[0] * s, p[1] * s, (p[2] - lo[2]) * s) for p in mesh.positions]
    # center X/Y
    lo, hi = mesh.bounds()
    cx = 0.5 * (lo[0] + hi[0])
    cy = 0.5 * (lo[1] + hi[1])
    mesh.positions = [(p[0] - cx, p[1] - cy, p[2]) for p in mesh.positions]
    return mesh
