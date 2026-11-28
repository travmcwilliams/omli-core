"""Decide which render lane a project needs, and say why.

Two lanes exist because they measure differently on different work:

``ffmpeg``  compiles per-clip filterchains. ~2x realtime. Cannot express
            keyframed masks over a stacked composite.
``cv2``     composites in Python per frame. Measured 1.09x realtime at two
            layers, 0.72x at four, with a real feathered mask per frame.

The router is a pure function of the document, which is what makes risk r2 -
the two lanes disagreeing - testable rather than hoped about. It always
returns its reasons, so a render that took the slow lane can always say what
forced it there rather than leaving you guessing.

The rule is conservative in one direction on purpose: anything the ffmpeg lane
cannot provably express goes to cv2. A wrong answer toward cv2 costs seconds;
a wrong answer toward ffmpeg costs a silently incorrect film.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from omli.editlab import effects as fx
from omli.editlab.document import Project

FFMPEG, CV2 = "ffmpeg", "cv2"


@dataclass
class Route:
    lane: str
    reasons: list[str] = field(default_factory=list)

    @property
    def composited(self) -> bool:
        return self.lane == CV2

    def __str__(self) -> str:
        if not self.reasons:
            return f"{self.lane} (nothing requires compositing)"
        return f"{self.lane}: " + "; ".join(self.reasons)


def overlaps(proj: Project) -> list[str]:
    """Instants where more than one video layer carries a clip.

    A single video layer with sequential clips is a cut, which ffmpeg handles.
    Two layers live at once is a composite, which it does not.
    """
    reasons: list[str] = []
    layers = [l for l in proj.video_layers()]
    if len(layers) < 2:
        return reasons
    spans: list[tuple[float, float, str]] = []
    for lay in layers:
        for c in proj.clips_on(lay.id):
            spans.append((float(c.t0), float(c.t1), c.id))
    spans.sort()
    by_layer = {c.id: c.layer for c in proj.clips}
    for i, (a0, a1, aid) in enumerate(spans):
        for b0, b1, bid in spans[i + 1:]:
            if b0 >= a1:
                break
            if by_layer[aid] != by_layer[bid]:
                reasons.append(f"clips {aid} and {bid} overlap across layers")
                return reasons
    return reasons


def route(proj: Project) -> Route:
    """Which lane, and why."""
    reasons: list[str] = []

    for c in proj.clips:
        if c.masks:
            reasons.append(f"clip {c.id} has {len(c.masks)} mask(s)")
            break

    if not reasons:
        for c in proj.clips:
            if c.transition_s > 0:
                # a cross-dissolve needs both clips live at once. The ffmpeg
                # lane concatenates, so it would render a hard cut here and
                # silently disagree with the compositor.
                reasons.append(f"clip {c.id} has a {c.transition_s:.2f}s transition")
                break

    if not reasons:
        for c in proj.clips:
            if c.caption:
                reasons.append(f"clip {c.id} has a burned-in caption")
                break

    if not reasons:
        reasons.extend(overlaps(proj))

    if not reasons:
        for c in proj.clips:
            if c.blend and c.blend != "normal":
                reasons.append(f"clip {c.id} uses blend mode {c.blend!r}")
                break

    if not reasons:
        for lay in proj.layers:
            if lay.blend and lay.blend != "normal":
                reasons.append(f"layer {lay.id} uses blend mode {lay.blend!r}")
                break

    if not reasons and proj.fx:
        # a free-floating effect applies to a composite of whatever is beneath
        # it, which is a composite by definition
        reasons.append(f"{len(proj.fx)} free-floating effect span(s)")

    if not reasons:
        for c in proj.clips:
            for e in c.effects:
                if not e.enabled:
                    continue
                try:
                    if fx.get(e.name).cv2_only:
                        reasons.append(f"effect {e.name!r} has no ffmpeg lane")
                        break
                except fx.UnknownEffect:
                    # an unknown effect is a validation problem, not a routing
                    # one; route conservatively and let validate() report it
                    reasons.append(f"effect {e.name!r} is not registered")
                    break
            if reasons:
                break

    if not reasons:
        for c in proj.clips:
            if _is_animated_effect(c):
                reasons.append(f"clip {c.id} has keyframed effect parameters")
                break

    return Route(CV2 if reasons else FFMPEG, reasons)


def _is_animated_effect(clip) -> bool:
    """Keyframed EFFECT parameters force cv2.

    ffmpeg can animate some parameters through expressions, but not all of
    them and not uniformly - so rather than maintain a per-effect list of what
    is animatable in filter syntax, any animated effect parameter takes the
    lane that certainly handles it. Keyframed opacity and transform are
    excluded because the ffmpeg lane handles those explicitly.
    """
    from omli.editlab import keyframes as kf
    for e in clip.effects:
        if not e.enabled:
            continue
        for v in e.params.values():
            if kf.is_animated(v):
                return True
    return False


def conformable(proj: Project) -> bool:
    """Whether this project can be rendered down BOTH lanes.

    Only such projects can be used as conformance fixtures - which is the
    test that keeps the two lanes honest with each other.
    """
    return route(proj).lane == FFMPEG
