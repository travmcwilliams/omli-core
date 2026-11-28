"""meshcore — minimal mesh engine for custom Blender / Unreal exports.

Authoring space is **Z-up, right-handed, metres, counter-clockwise front faces** (the
same as Blender). ``omli.meshcore.convert`` maps that onto each target engine, including
the winding reversal that a handedness change requires.

Typical use::

    from omli.meshcore import primitives, export_gltf, export_obj

    m = primitives.cylinder(radius=0.3, height=2.0, segments=24)
    export_gltf.write_glb(m, "post.glb")               # -> Blender or Unreal
    export_obj.write_obj(m, "post.obj", target="unreal")

Stdlib-only, matching omli.procveg.
"""
from omli.meshcore.convert import TARGETS, describe, target_matrix, to_target
from omli.meshcore.export_gltf import build_gltf, write_glb, write_gltf
from omli.meshcore.export_obj import write_obj
from omli.meshcore.mesh import (
    IDENTITY,
    MeshData,
    Submesh,
    center,
    flip_winding,
    iter_triangles,
    mat_multiply,
    mat_rotate,
    mat_scale,
    mat_translate,
    merge,
    recompute_normals,
    scale_to_height,
    transform,
)

__all__ = [
    "IDENTITY",
    "MeshData",
    "Submesh",
    "TARGETS",
    "build_gltf",
    "center",
    "describe",
    "flip_winding",
    "iter_triangles",
    "mat_multiply",
    "mat_rotate",
    "mat_scale",
    "mat_translate",
    "merge",
    "recompute_normals",
    "scale_to_height",
    "target_matrix",
    "to_target",
    "transform",
    "write_glb",
    "write_gltf",
    "write_obj",
]
