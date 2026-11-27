"""glTF 2.0 / GLB export. Pure stdlib — no external glTF library.

glTF is the preferred interchange for both targets: Blender imports it natively, and
Unreal reads it through the Interchange pipeline. It carries a scene graph, materials,
and unit metadata, none of which OBJ has.

Two conventions are handled here that callers otherwise get wrong:

**Axis.** The spec mandates **Y-up, right-handed, metres**. So this exporter always
converts authoring space (Z-up) to glTF space, regardless of which engine will consume
the file — writing a "glTF in Unreal space" produces a file every importer then rotates
again. Let Unreal's importer do the Unreal conversion; it knows the file is Y-up.

**UV origin.** glTF puts (0,0) at the **top-left** of the image; authoring space and OBJ
put it at the bottom-left. V is flipped on write, so textures do not come in upside down.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

from omli.meshcore.convert import to_target
from omli.meshcore.mesh import MeshData, Submesh

# glTF component types
_FLOAT = 5126
_UNSIGNED_SHORT = 5123
_UNSIGNED_INT = 5125

# bufferView targets
_ARRAY_BUFFER = 34962
_ELEMENT_ARRAY_BUFFER = 34963

_GLB_MAGIC = 0x46546C67
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942


class _Buffer:
    """Accumulates binary data and the bufferViews/accessors that describe it."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.views: list[dict] = []
        self.accessors: list[dict] = []

    def _align(self, boundary: int = 4) -> None:
        # glTF requires each bufferView to start on a multiple of its component size.
        # Padding to 4 satisfies every type used here.
        while len(self.data) % boundary:
            self.data.append(0)

    def add_view(self, payload: bytes, target: int | None) -> int:
        self._align()
        view = {"buffer": 0, "byteOffset": len(self.data), "byteLength": len(payload)}
        if target is not None:
            view["target"] = target
        self.data.extend(payload)
        self.views.append(view)
        return len(self.views) - 1

    def add_accessor(self, accessor: dict) -> int:
        self.accessors.append(accessor)
        return len(self.accessors) - 1


def _vec_accessor(buf: _Buffer, values, kind: str, *, with_bounds: bool) -> int:
    comps = {"VEC2": 2, "VEC3": 3, "VEC4": 4}[kind]
    flat: list[float] = []
    for v in values:
        flat.extend(v)
    payload = struct.pack(f"<{len(flat)}f", *flat)
    view = buf.add_view(payload, _ARRAY_BUFFER)
    accessor = {
        "bufferView": view,
        "componentType": _FLOAT,
        "count": len(values),
        "type": kind,
    }
    if with_bounds and values:
        # POSITION accessors must carry min/max; validators reject files without them.
        cols = list(zip(*values))
        accessor["min"] = [float(min(c)) for c in cols]
        accessor["max"] = [float(max(c)) for c in cols]
    return buf.add_accessor(accessor)


def _index_accessor(buf: _Buffer, indices: list[int], vertex_count: int) -> int:
    # Use 16-bit indices when they fit; halves file size on typical props.
    if vertex_count <= 0xFFFF:
        payload = struct.pack(f"<{len(indices)}H", *indices)
        ctype = _UNSIGNED_SHORT
    else:
        payload = struct.pack(f"<{len(indices)}I", *indices)
        ctype = _UNSIGNED_INT
    view = buf.add_view(payload, _ELEMENT_ARRAY_BUFFER)
    return buf.add_accessor(
        {
            "bufferView": view,
            "componentType": ctype,
            "count": len(indices),
            "type": "SCALAR",
        }
    )


def build_gltf(mesh: MeshData, *, name: str = "", yaw_deg: float = 0.0) -> tuple[dict, bytes]:
    """Return (gltf json dict, binary buffer) for a mesh given in authoring space.

    Optional ``mesh.meta['base_color_image']``: path to PNG/JPEG or raw PNG/JPEG bytes.
    When set with UVs, embeds as baseColorTexture (full photo detail for Blender/Unreal).
    """
    mesh.validate()
    out = to_target(mesh, "gltf", yaw_deg=yaw_deg)
    name = name or str(out.meta.get("name") or "mesh")

    buf = _Buffer()
    attributes: dict[str, int] = {
        "POSITION": _vec_accessor(buf, out.positions, "VEC3", with_bounds=True)
    }
    if out.normals:
        attributes["NORMAL"] = _vec_accessor(buf, out.normals, "VEC3", with_bounds=False)
    if out.uvs:
        # glTF UV origin is top-left; ours is bottom-left.
        flipped = [(u, 1.0 - v) for u, v in out.uvs]
        attributes["TEXCOORD_0"] = _vec_accessor(buf, flipped, "VEC2", with_bounds=False)
    if out.colors:
        # COLOR_0 as float VEC4 (0..1). Blender + Unreal Interchange both read this.
        attributes["COLOR_0"] = _vec_accessor(buf, out.colors, "VEC4", with_bounds=False)

    # Optional embedded albedo for photographic detail
    images: list[dict] = []
    textures: list[dict] = []
    tex_index: int | None = None
    img_src = out.meta.get("base_color_image")
    if img_src is not None and out.uvs:
        img_bytes, mime = _load_image_bytes(img_src)
        if img_bytes:
            view = buf.add_view(img_bytes, None)
            images.append({"bufferView": view, "mimeType": mime})
            textures.append({"source": 0})
            tex_index = 0

    submeshes = out.submeshes or [Submesh(name, "default", 0, out.triangle_count())]
    materials: list[str] = []
    primitives = []
    for sm in submeshes:
        if sm.count <= 0:
            continue
        sub_indices = out.indices[sm.start * 3 : (sm.start + sm.count) * 3]
        prim = {
            "attributes": attributes,
            "indices": _index_accessor(buf, sub_indices, out.vertex_count()),
            "mode": 4,  # TRIANGLES
        }
        if sm.material not in materials:
            materials.append(sm.material)
        prim["material"] = materials.index(sm.material)
        primitives.append(prim)

    mat_defs = []
    for m in materials:
        pbr: dict = {
            "baseColorFactor": [1.0, 1.0, 1.0, 1.0],
            "metallicFactor": 0.0,
            "roughnessFactor": 0.85,
        }
        if tex_index is not None:
            pbr["baseColorTexture"] = {"index": tex_index}
        elif out.colors:
            pbr["baseColorFactor"] = [1.0, 1.0, 1.0, 1.0]
        else:
            pbr["baseColorFactor"] = [0.8, 0.8, 0.8, 1.0]
        mat_defs.append(
            {
                "name": m,
                "pbrMetallicRoughness": pbr,
                "doubleSided": True,
            }
        )

    gltf: dict = {
        "asset": {"version": "2.0", "generator": "omli.meshcore"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": name}],
        "meshes": [{"name": name, "primitives": primitives}],
        "materials": mat_defs,
        "accessors": buf.accessors,
        "bufferViews": buf.views,
        "buffers": [{"byteLength": len(buf.data)}],
    }
    if images:
        gltf["images"] = images
        gltf["textures"] = textures
    return gltf, bytes(buf.data)


def _load_image_bytes(src) -> tuple[bytes | None, str]:
    """Return (bytes, mime) from path or raw bytes."""
    if isinstance(src, (bytes, bytearray)):
        raw = bytes(src)
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            return raw, "image/png"
        if raw[:2] == b"\xff\xd8":
            return raw, "image/jpeg"
        return raw, "image/png"
    try:
        path = Path(str(src))
        if not path.is_file():
            return None, "image/png"
        raw = path.read_bytes()
        ext = path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(ext, "image/png")
        return raw, mime
    except OSError:
        return None, "image/png"


def write_glb(
    mesh: MeshData,
    path: str | Path,
    *,
    name: str = "",
    yaw_deg: float = 0.0,
) -> Path:
    """Write a self-contained binary .glb."""
    gltf, binary = build_gltf(mesh, name=name, yaw_deg=yaw_deg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    # Chunks are padded to 4 bytes: JSON with spaces, BIN with zeros (spec requirement).
    json_bytes += b" " * ((4 - len(json_bytes) % 4) % 4)
    binary += b"\x00" * ((4 - len(binary) % 4) % 4)

    total = 12 + 8 + len(json_bytes) + (8 + len(binary) if binary else 0)
    with open(path, "wb") as handle:
        handle.write(struct.pack("<III", _GLB_MAGIC, 2, total))
        handle.write(struct.pack("<II", len(json_bytes), _CHUNK_JSON))
        handle.write(json_bytes)
        if binary:
            handle.write(struct.pack("<II", len(binary), _CHUNK_BIN))
            handle.write(binary)
    return path


def write_gltf(
    mesh: MeshData,
    path: str | Path,
    *,
    name: str = "",
    yaw_deg: float = 0.0,
) -> Path:
    """Write .gltf (JSON) plus a sibling .bin."""
    gltf, binary = build_gltf(mesh, name=name, yaw_deg=yaw_deg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    bin_path = path.with_suffix(".bin")
    bin_path.write_bytes(binary)
    gltf["buffers"][0]["uri"] = bin_path.name
    path.write_text(json.dumps(gltf, indent=2) + "\n", encoding="utf-8")
    return path
