"""Coordinate-system and unit conversion between authoring space and target engines.

This is the part that is easy to get subtly wrong and expensive to debug, so the
conventions are written down explicitly rather than buried in an export function.

**Authoring space** (everything in omli.meshcore): **Z-up, right-handed, metres,
counter-clockwise front faces.** Same as Blender, which makes Blender the identity target.

Target conventions:

===========  =====  ============  ==========  ==================================
target       up     handedness    unit        transform from authoring space
===========  =====  ============  ==========  ==================================
blender      Z      right         metre       identity
unreal       Z      **left**      centimetre  negate Y, scale 100  (MIRROR)
gltf         Y      right         metre       rotate -90 deg about X
roblox       Y      right         stud        rotate -90 deg about X, scale 1/0.28
===========  =====  ============  ==========  ==================================

The trap: any mirroring transform has a **negative determinant**, which reverses face
orientation. Geometry looks right but lighting is inverted and backface culling eats the
surface. ``omli.meshcore.mesh.transform`` detects this and reverses triangle winding
automatically, so use it rather than applying matrices by hand.

Note on Unreal "forward": negating Y converts handedness while keeping Z up, which is
what correctness requires. It does not align semantic forward (Blender authors toward
-Y; Unreal's forward is +X). Pass ``yaw_deg`` if you want the asset to face down +X.
"""
from __future__ import annotations

from dataclasses import dataclass

from omli.meshcore.mesh import (
    Mat4,
    MeshData,
    mat_multiply,
    mat_rotate,
    mat_scale,
    transform,
)

# 1 Roblox stud = 0.28 metres.
STUDS_PER_METRE = 1.0 / 0.28


@dataclass(frozen=True)
class Target:
    id: str
    label: str
    up: str
    handedness: str
    unit: str
    unit_scale: float
    notes: str = ""


TARGETS: dict[str, Target] = {
    "blender": Target(
        id="blender",
        label="Blender",
        up="Z",
        handedness="right",
        unit="metre",
        unit_scale=1.0,
        notes="Identity — authoring space matches Blender.",
    ),
    "unreal": Target(
        id="unreal",
        label="Unreal Engine",
        up="Z",
        handedness="left",
        unit="centimetre",
        unit_scale=100.0,
        notes="Mirrors Y to change handedness; winding is reversed to compensate.",
    ),
    "gltf": Target(
        id="gltf",
        label="glTF 2.0",
        up="Y",
        handedness="right",
        unit="metre",
        unit_scale=1.0,
        notes="Y-up per spec. Preferred interchange into both Blender and Unreal.",
    ),
    "roblox": Target(
        id="roblox",
        label="Roblox",
        up="Y",
        handedness="right",
        unit="stud",
        unit_scale=STUDS_PER_METRE,
        notes="1 stud = 0.28 m.",
    ),
}


def target_matrix(target_id: str, *, yaw_deg: float = 0.0) -> Mat4:
    """Matrix taking authoring space to ``target_id``.

    ``yaw_deg`` is applied first, about the authoring up-axis (Z), for aligning semantic
    forward before the space conversion.
    """
    if target_id not in TARGETS:
        raise KeyError(f"unknown target {target_id!r}; have {sorted(TARGETS)}")

    m: Mat4 = mat_rotate("z", yaw_deg) if yaw_deg else _IDENTITY

    if target_id == "blender":
        space: Mat4 = _IDENTITY
    elif target_id == "unreal":
        # Negate Y: Z-up right-handed -> Z-up left-handed. Determinant -1 (mirror).
        space = mat_scale(1.0, -1.0, 1.0)
    elif target_id in ("gltf", "roblox"):
        # Z-up -> Y-up: authoring +Z becomes target +Y, authoring +Y becomes target -Z.
        space = mat_rotate("x", -90.0)
    else:  # pragma: no cover - guarded by the membership check above
        raise KeyError(target_id)

    scale = TARGETS[target_id].unit_scale
    m = mat_multiply(space, m)
    if scale != 1.0:
        m = mat_multiply(mat_scale(scale), m)
    return m


def to_target(mesh: MeshData, target_id: str, *, yaw_deg: float = 0.0) -> MeshData:
    """Convert a mesh from authoring space into a target engine's space.

    Winding is reversed automatically when the transform mirrors.
    """
    out = transform(mesh, target_matrix(target_id, yaw_deg=yaw_deg))
    out.meta = dict(out.meta)
    out.meta["target"] = target_id
    out.meta["unit"] = TARGETS[target_id].unit
    return out


def describe(target_id: str) -> str:
    t = TARGETS[target_id]
    return (
        f"{t.label}: {t.up}-up, {t.handedness}-handed, {t.unit} "
        f"(scale x{t.unit_scale:g}). {t.notes}"
    )


_IDENTITY: Mat4 = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
)
