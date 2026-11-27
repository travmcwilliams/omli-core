"""Edit Lab - a layered timeline editor with keyframed masks.

The engine half of OMLi Studio's video platform. Reel Lab seeds a project
one-way (storyboard -> timeline) and Edit Lab owns it from there, so the
storyboard format never has to learn what a mask is.

Core is domain-free per Primitive 1: nothing here names a subject vocabulary,
a clip library or a model. ``packs/editlab.yaml`` supplies all of it.

Modules, ordered by how much of the world they need:

``keyframes``   evaluate an animatable value at a time. Pure.
``document``    the project model and its validation. Pure.
``effects``     the registry - one name, an ffmpeg string AND a cv2 function.
``masks``       shapes, roto, chroma and cached mattes, all as one grey plane.
``router``      which render lane this project needs, and why. Pure.
``compositor``  build one output frame from the layer stack. cv2, uint8 only.
``engine``      decode, route, render, ledger. The only part that shells out.

Two lanes exist because they were measured, not assumed. ffmpeg filterchains
run ~2x realtime but cannot express a keyframed mask over a stacked composite;
the cv2 compositor runs 1.09x realtime at two layers and 0.72x at four, with a
real feathered mask per frame. The router picks, conservatively toward cv2:
a wrong answer that way costs seconds, the other way costs a wrong film.
"""

from omli.editlab.document import (Clip, EffectRef, FxSpan, Layer, Mask,
                                   Project, validate)
from omli.editlab.keyframes import anim, value_at
from omli.editlab.router import route

__all__ = ["Project", "Layer", "Clip", "Mask", "EffectRef", "FxSpan",
           "validate", "route", "anim", "value_at"]
