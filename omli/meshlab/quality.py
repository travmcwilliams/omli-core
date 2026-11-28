"""Deterministic mesh quality gates for Mesh Lab (Primitive 2 post-call).

Detects paper-thin depth_relief plates and other ship-blockers so a job can
pass/fail without an LLM. Thresholds come from the pack (``quality`` section).
"""
from __future__ import annotations

from typing import Any

from omli.meshcore.mesh import MeshData


def mesh_extent_metrics(mesh: MeshData) -> dict[str, float]:
    """Axis extents in metres (authoring X/Y/Z)."""
    size = mesh.size()
    sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
    height = max(sz, 1e-9)
    # Thin axis among horizontal: depth for a standing humanoid is usually Y
    horizontal = sorted([sx, sy])
    thin_h = horizontal[0]
    wide_h = horizontal[1]
    return {
        "size_x_m": sx,
        "size_y_m": sy,
        "size_z_m": sz,
        "height_m": height,
        "thin_horizontal_m": thin_h,
        "wide_horizontal_m": wide_h,
        "thinness_ratio": thin_h / height,  # depth_relief ~0.02–0.15; solid ~0.15–0.45
        "aspect_width_height": wide_h / height,
        "vertex_count": float(mesh.vertex_count()),
        "triangle_count": float(mesh.triangle_count()),
    }


def evaluate_mesh(
    mesh: MeshData,
    *,
    pack: dict | None = None,
    method_id: str | None = None,
) -> dict[str, Any]:
    """Return quality report. ``pass`` is False when ship gates fail.

    Preview methods (``depth_relief``) may fail solid gates without blocking
    the job — they set ``solid_ok`` False and ``preview_only`` True.
    """
    pack = pack or {}
    q = dict(pack.get("quality") or {})
    metrics = mesh_extent_metrics(mesh)
    min_thin = float(q.get("min_thinness_ratio") or 0.12)
    min_tris = int(q.get("min_triangles") or 200)
    max_tris = int(q.get("max_triangles") or 2_000_000)
    min_height = float(q.get("min_height_m") or 0.3)
    max_height = float(q.get("max_height_m") or 3.5)

    failures: list[str] = []
    if metrics["triangle_count"] < min_tris:
        failures.append(f"too_few_triangles:{int(metrics['triangle_count'])}<{min_tris}")
    if metrics["triangle_count"] > max_tris:
        failures.append(f"too_many_triangles:{int(metrics['triangle_count'])}>{max_tris}")
    if not (min_height <= metrics["height_m"] <= max_height):
        failures.append(
            f"height_out_of_range:{metrics['height_m']:.3f} not in [{min_height},{max_height}]"
        )

    solid_ok = metrics["thinness_ratio"] >= min_thin
    if not solid_ok:
        failures.append(
            f"paper_thin_plate:thinness_ratio={metrics['thinness_ratio']:.4f}<{min_thin}"
        )

    mid = method_id or str((mesh.meta or {}).get("method") or "")
    preview_only = mid in set(q.get("preview_methods") or ["depth_relief"])
    # Ship gate: solid methods must be solid; preview methods always "pass" job but solid_ok false
    if preview_only:
        ship_pass = metrics["triangle_count"] >= min_tris and (
            min_height <= metrics["height_m"] <= max_height
        )
        ship_failures = [f for f in failures if not f.startswith("paper_thin")]
    else:
        ship_pass = len(failures) == 0
        ship_failures = list(failures)

    return {
        "pass": ship_pass,
        "solid_ok": solid_ok,
        "preview_only": preview_only,
        "method_id": mid,
        "metrics": metrics,
        "thresholds": {
            "min_thinness_ratio": min_thin,
            "min_triangles": min_tris,
            "max_triangles": max_tris,
            "min_height_m": min_height,
            "max_height_m": max_height,
        },
        "failures": ship_failures,
        "all_findings": failures,
        "turn_test": (
            "FAIL — mesh is a paper plate when rotated (depth_relief class)"
            if not solid_ok
            else "PASS — horizontal thickness vs height looks volumetric"
        ),
    }
