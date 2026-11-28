"""Animatable values, and the one evaluator every parameter goes through.

Any numeric parameter in the document is either a plain number or a keyframe
track. Keeping both shapes behind one ``value_at`` call is what lets an effect
declare a parameter as numeric and get animation for free, with no per-effect
animation code anywhere.

A track is a list of keyframes sorted by time. Between two keyframes the value
is interpolated using the easing declared on the **left** one - easing describes
the segment leaving a keyframe, which is the convention every editor uses and
the opposite of what people usually guess.

Outside the track the value holds: before the first keyframe it is the first
value, after the last it is the last. It never extrapolates, because a
parameter that keeps climbing past its last keyframe is never what was meant.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

#: Named easings, as cubic-bezier control points (x1, y1, x2, y2), matching CSS.
EASINGS: dict[str, tuple[float, float, float, float]] = {
    "linear": (0.0, 0.0, 1.0, 1.0),
    "ease": (0.25, 0.1, 0.25, 1.0),
    "ease-in": (0.42, 0.0, 1.0, 1.0),
    "ease-out": (0.0, 0.0, 0.58, 1.0),
    "ease-in-out": (0.42, 0.0, 0.58, 1.0),
}

#: "hold" is not a curve - it is the absence of interpolation, and it has to be
#: handled before any curve maths runs.
HOLD = "hold"


class KeyframeError(ValueError):
    pass


def _bezier_x(t: float, x1: float, x2: float) -> float:
    u = 1.0 - t
    return 3 * u * u * t * x1 + 3 * u * t * t * x2 + t * t * t


def _bezier_y(t: float, y1: float, y2: float) -> float:
    u = 1.0 - t
    return 3 * u * u * t * y1 + 3 * u * t * t * y2 + t * t * t


def _dx(t: float, x1: float, x2: float) -> float:
    u = 1.0 - t
    return 3 * u * u * x1 + 6 * u * t * (x2 - x1) + 3 * t * t * (1 - x2)


def bezier_ease(p: float, cp: Sequence[float]) -> float:
    """Map linear progress 0..1 through a cubic-bezier curve.

    The curve is parameterised by its own ``t``, not by ``x``, so finding the
    ``y`` for a given ``x`` needs a solve. Newton converges in a handful of
    iterations for the well-behaved curves an easing is; bisection is the
    fallback for the pathological ones (control points outside 0..1, which
    an overshoot easing legitimately uses).
    """
    x1, y1, x2, y2 = (float(c) for c in cp)
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    if x1 == y1 and x2 == y2:
        return p  # the curve is the identity; skip the solve

    t = p
    for _ in range(8):
        err = _bezier_x(t, x1, x2) - p
        if abs(err) < 1e-6:
            return _bezier_y(t, y1, y2)
        d = _dx(t, x1, x2)
        if abs(d) < 1e-9:
            break
        t -= err / d

    lo, hi = 0.0, 1.0
    t = p
    for _ in range(24):
        x = _bezier_x(t, x1, x2)
        if abs(x - p) < 1e-6:
            break
        if x < p:
            lo = t
        else:
            hi = t
        t = (lo + hi) / 2
    return _bezier_y(t, y1, y2)


def resolve_ease(kf: Mapping[str, Any]) -> tuple[str, Sequence[float]]:
    """``(kind, control_points)`` for one keyframe's outgoing segment."""
    ease = kf.get("ease") or "linear"
    if ease == HOLD:
        return HOLD, (0.0, 0.0, 1.0, 1.0)
    cp = kf.get("cp")
    if cp:
        if len(cp) != 4:
            raise KeyframeError(f"bezier control points must be 4 numbers, got {cp!r}")
        return "bezier", tuple(float(c) for c in cp)
    if ease not in EASINGS:
        raise KeyframeError(
            f"unknown easing {ease!r} - known: {', '.join(sorted(EASINGS))}, {HOLD}")
    return ease, EASINGS[ease]


def is_animated(value: Any) -> bool:
    return isinstance(value, Mapping) and "kf" in value


def track(value: Any) -> list[dict]:
    """The keyframe list of an animatable value, sorted and validated."""
    if not is_animated(value):
        return []
    kfs = list(value.get("kf") or [])
    if not kfs:
        raise KeyframeError("an animated value needs at least one keyframe")
    for kf in kfs:
        if "t" not in kf or "v" not in kf:
            raise KeyframeError(f"keyframe needs 't' and 'v': {kf!r}")
    return sorted(kfs, key=lambda k: float(k["t"]))


def value_at(value: Any, t: float) -> Any:
    """Evaluate a plain or animated value at time ``t`` seconds.

    Holds outside the track rather than extrapolating.
    """
    if not is_animated(value):
        return value
    kfs = track(value)
    if len(kfs) == 1:
        return kfs[0]["v"]

    t = float(t)
    if t <= float(kfs[0]["t"]):
        return kfs[0]["v"]
    if t >= float(kfs[-1]["t"]):
        return kfs[-1]["v"]

    lo = kfs[0]
    for nxt in kfs[1:]:
        if t < float(nxt["t"]):
            hi = nxt
            break
        lo = nxt
    else:  # pragma: no cover - the bounds check above already covers this
        return kfs[-1]["v"]

    t0, t1 = float(lo["t"]), float(hi["t"])
    v0, v1 = lo["v"], hi["v"]
    if t1 <= t0:
        return v1

    kind, cp = resolve_ease(lo)
    if kind == HOLD:
        return v0

    p = bezier_ease((t - t0) / (t1 - t0), cp)
    return _lerp(v0, v1, p)


def _lerp(a: Any, b: Any, p: float) -> Any:
    """Interpolate numbers, and element-wise for equal-length sequences.

    Sequences matter: a colour, a position, or a roto vertex is a list, and
    animating them element-wise is what makes those parameters keyframable
    without any special casing at the call site.
    """
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a + (b - a) * p
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        if len(a) != len(b):
            # a shape that changes vertex count cannot be tweened; snapping to
            # the outgoing value is wrong but visible, which beats a crash
            return a if p < 1.0 else b
        return [_lerp(x, y, p) for x, y in zip(a, b)]
    # non-numeric (a string enum, a bool) steps at the segment end
    return a if p < 1.0 else b


def anim(*pairs: tuple[float, Any], ease: str = "linear") -> dict:
    """Build an animated value. ``anim((0, 0), (2, 100), ease="ease-in-out")``."""
    return {"kf": [{"t": float(t), "v": v, "ease": ease} for t, v in pairs]}


def span(value: Any) -> tuple[float, float] | None:
    """``(first_t, last_t)`` of an animated value, or None if it is static."""
    if not is_animated(value):
        return None
    kfs = track(value)
    return float(kfs[0]["t"]), float(kfs[-1]["t"])
