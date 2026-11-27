"""Mesh Lab — image → engine-ready 3D mesh for Blender and Unreal.

Domain paths/method knobs live in ``packs/meshlab.yaml`` (Primitive 1).
This package builds geometry and writes GLB via ``omli.meshcore``; it never
talks to Blender or Unreal process hosts directly (export drop folders + optional
Blender prep script only).
"""
from omli.meshlab.multiview import multiview_to_mesh
from omli.meshlab.pipeline import build_from_image, load_pack, list_jobs, prepare_turnaround
from omli.meshlab.quality import evaluate_mesh
from omli.meshlab.relief import image_to_relief_mesh
from omli.meshlab.visual_hull import visual_hull_to_mesh
from omli.meshlab import turnaround

__all__ = [
    "build_from_image",
    "evaluate_mesh",
    "image_to_relief_mesh",
    "list_jobs",
    "load_pack",
    "multiview_to_mesh",
    "prepare_turnaround",
    "turnaround",
    "visual_hull_to_mesh",
]
