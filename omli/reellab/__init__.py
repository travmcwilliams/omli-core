"""Reel Lab - cut a storyboard of shots out of a clip library into one reel.

The Studio surface for assembling short-form video from clips somebody else
recorded: choose shots, order them, trim each one, apply a look, burn captions,
render.

Core is domain-free per Primitive 1. This package names no clip library, no
sport and no subject vocabulary - the library manifest path, the output
formats, the filter presets and the caption styling all arrive from
``packs/reellab.yaml``. Point the pack somewhere else and the same code cuts
cooking clips.

Four pieces, split by what they need to run:

``library``    read a fetch manifest into shots. Pure, needs a file.
``storyboard`` order, trim and validate shots into a timeline. Pure.
``looks``      named filter chains -> ffmpeg filtergraph strings. Pure.
``render``     ffmpeg. The only part that shells out.

The pure three are where the decisions live, so they are testable without a
codec, and ``render`` stays a thin translation of an already-decided timeline.
"""

from omli.reellab.library import Clip, load_library
from omli.reellab.looks import LOOKS, build_filtergraph, resolve_look
from omli.reellab.storyboard import Shot, Storyboard, build_timeline, validate

__all__ = [
    "Clip", "load_library",
    "Shot", "Storyboard", "build_timeline", "validate",
    "LOOKS", "build_filtergraph", "resolve_look",
]
