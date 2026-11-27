"""The effect registry: one name, two lanes, declared parameters.

Every effect provides both an ffmpeg filter string and a cv2 function, because
the router sends a timeline down whichever lane it needs and an effect that
exists in only one of them would silently change what a project looks like
depending on whether it happens to contain a mask.

Core owns the implementations; ``packs/editlab.yaml`` names and parameterises
them. A pack can compose and re-preset effects but cannot invent pixel maths -
that is Primitive 1, and it is also what keeps the two lanes in step.

Parameters are declared, not inferred. A declared numeric parameter is
keyframable for free (see keyframes.py); the declaration is also what lets the
UI build an inspector without knowing about any specific effect.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import numpy as np

from omli.editlab import keyframes as kf

#: Parameter types the inspector and the keyframe evaluator understand.
#: TEXT is free text and is deliberately NOT keyframable-by-interpolation -
#: `resolve` passes it through untouched, because there is no halfway between
#: two words and pretending otherwise would produce garbage mid-transition.
NUMBER, COLOR, CHOICE, BOOL, TEXT = "number", "color", "choice", "bool", "text"


class UnknownEffect(KeyError):
    """An effect nobody registered. Never guessed at, never silently skipped."""


@dataclass
class Param:
    name: str
    kind: str = NUMBER
    default: Any = 0.0
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()

    def clamp(self, value: Any) -> Any:
        if self.kind != NUMBER or not isinstance(value, (int, float)):
            return value
        if self.lo is not None:
            value = max(self.lo, value)
        if self.hi is not None:
            value = min(self.hi, value)
        return value


@dataclass
class Effect:
    name: str
    params: tuple[Param, ...] = ()
    #: (resolved_params) -> ffmpeg filter string, or "" for a no-op
    ffmpeg: Callable[[Mapping[str, Any]], str] | None = None
    #: (frame_bgr_uint8, resolved_params) -> frame. cv2 lane.
    cv2: Callable[[np.ndarray, Mapping[str, Any]], np.ndarray] | None = None
    #: an effect that cannot be expressed as an ffmpeg filter forces the cv2
    #: lane for any timeline that uses it. Declared, not discovered at render.
    cv2_only: bool = False
    category: str = "effect"
    doc: str = ""

    def defaults(self) -> dict[str, Any]:
        return {p.name: p.default for p in self.params}

    def resolve(self, params: Mapping[str, Any], t: float) -> dict[str, Any]:
        """Evaluate every parameter at time ``t``, filling defaults and clamping."""
        out = self.defaults()
        for p in self.params:
            if p.name in params:
                out[p.name] = p.clamp(kf.value_at(params[p.name], t))
        return out


REGISTRY: dict[str, Effect] = {}


def register(effect: Effect) -> Effect:
    if effect.name in REGISTRY:
        raise ValueError(f"effect {effect.name!r} is already registered")
    if effect.cv2 is None:
        raise ValueError(f"effect {effect.name!r} has no cv2 implementation")
    if effect.ffmpeg is None and not effect.cv2_only:
        raise ValueError(
            f"effect {effect.name!r} has no ffmpeg implementation and is not "
            f"marked cv2_only - one lane would silently differ from the other")
    REGISTRY[effect.name] = effect
    return effect


def get(name: str) -> Effect:
    try:
        return REGISTRY[name]
    except KeyError:
        raise UnknownEffect(
            f"effect {name!r} is not registered - known: "
            f"{', '.join(sorted(REGISTRY))}") from None


def names() -> list[str]:
    return sorted(REGISTRY)


def by_category() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, fx in sorted(REGISTRY.items()):
        out.setdefault(fx.category, []).append(name)
    return out


# ==========================================================================
# colour
# ==========================================================================

def _grade_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    out = frame
    contrast = float(p.get("contrast", 1.0))
    brightness = float(p.get("brightness", 0.0))
    if contrast != 1.0 or brightness != 0.0:
        # convertScaleAbs is the uint8 SIMD path; float32 here is 12x slower
        # for identical output, which is why it is banned in the hot path
        out = cv2.convertScaleAbs(out, alpha=contrast,
                                  beta=brightness - 128.0 * (contrast - 1.0))
    sat = float(p.get("saturation", 1.0))
    if sat != 1.0:
        hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV)
        hsv[..., 1] = cv2.convertScaleAbs(hsv[..., 1], alpha=sat, beta=0)[..., 0] \
            if hsv[..., 1].ndim == 3 else cv2.convertScaleAbs(hsv[..., 1], alpha=sat)
        out = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    return out


register(Effect(
    name="grade", category="colour",
    doc="contrast, brightness and saturation - the one every clip uses",
    params=(Param("contrast", NUMBER, 1.0, 0.0, 4.0),
            Param("brightness", NUMBER, 0.0, -128.0, 128.0),
            Param("saturation", NUMBER, 1.0, 0.0, 3.0)),
    ffmpeg=lambda p: (
        f"eq=contrast={float(p['contrast']):.4f}"
        f":brightness={float(p['brightness']) / 255.0:.4f}"
        f":saturation={float(p['saturation']):.4f}"),
    cv2=_grade_cv2,
))


def _temperature_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    k = float(p.get("amount", 0.0))
    if k == 0.0:
        return frame
    b, g, r = cv2.split(frame)
    r = cv2.convertScaleAbs(r, alpha=1.0 + k * 0.35)
    b = cv2.convertScaleAbs(b, alpha=1.0 - k * 0.35)
    return cv2.merge([b, g, r])


register(Effect(
    name="temperature", category="colour",
    doc="warm (+) or cool (-) by trading red against blue",
    params=(Param("amount", NUMBER, 0.0, -1.0, 1.0),),
    ffmpeg=lambda p: (
        f"colorbalance=rs={float(p['amount']) * 0.3:.4f}"
        f":bs={-float(p['amount']) * 0.3:.4f}"),
    cv2=_temperature_cv2,
))


def _bw_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    out = cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR)
    c = float(p.get("contrast", 1.0))
    return cv2.convertScaleAbs(out, alpha=c, beta=-128.0 * (c - 1.0)) if c != 1.0 else out


register(Effect(
    name="bw", category="colour", doc="desaturate to monochrome",
    params=(Param("contrast", NUMBER, 1.0, 0.0, 3.0),),
    ffmpeg=lambda p: f"hue=s=0,eq=contrast={float(p['contrast']):.4f}",
    cv2=_bw_cv2,
))


# ==========================================================================
# transform
# ==========================================================================

def _transform_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    h, w = frame.shape[:2]
    scale = float(p.get("scale", 1.0))
    rot = float(p.get("rotate", 0.0))
    dx, dy = float(p.get("x", 0.0)), float(p.get("y", 0.0))
    if scale == 1.0 and rot == 0.0 and dx == 0.0 and dy == 0.0:
        return frame
    m = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), rot, scale)
    m[0, 2] += dx
    m[1, 2] += dy
    return cv2.warpAffine(frame, m, (w, h), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))


register(Effect(
    name="transform", category="transform",
    doc="scale, rotate and offset about the frame centre",
    params=(Param("scale", NUMBER, 1.0, 0.01, 10.0),
            Param("rotate", NUMBER, 0.0, -360.0, 360.0),
            Param("x", NUMBER, 0.0), Param("y", NUMBER, 0.0)),
    ffmpeg=lambda p: (
        f"scale=iw*{float(p['scale']):.4f}:ih*{float(p['scale']):.4f},"
        f"rotate={float(p['rotate']):.4f}*PI/180:c=black"
        if float(p.get("rotate", 0)) else
        f"scale=iw*{float(p['scale']):.4f}:ih*{float(p['scale']):.4f}"),
    cv2=_transform_cv2,
))


def _crop_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    h, w = frame.shape[:2]
    l = int(max(0.0, min(0.49, float(p.get("left", 0.0)))) * w)
    r = int(max(0.0, min(0.49, float(p.get("right", 0.0)))) * w)
    t = int(max(0.0, min(0.49, float(p.get("top", 0.0)))) * h)
    b = int(max(0.0, min(0.49, float(p.get("bottom", 0.0)))) * h)
    if not (l or r or t or b):
        return frame
    cut = frame[t:h - b, l:w - r]
    # crop then restore the frame size, so the layer stack stays uniform
    return cv2.resize(cut, (w, h), interpolation=cv2.INTER_LINEAR)


register(Effect(
    name="crop", category="transform",
    doc="crop by fraction from each edge, then refill the frame",
    params=(Param("left", NUMBER, 0.0, 0.0, 0.49),
            Param("right", NUMBER, 0.0, 0.0, 0.49),
            Param("top", NUMBER, 0.0, 0.0, 0.49),
            Param("bottom", NUMBER, 0.0, 0.0, 0.49)),
    ffmpeg=lambda p: (
        f"crop=iw*{1 - float(p['left']) - float(p['right']):.4f}"
        f":ih*{1 - float(p['top']) - float(p['bottom']):.4f}"
        f":iw*{float(p['left']):.4f}:ih*{float(p['top']):.4f}"),
    cv2=_crop_cv2,
))


# ==========================================================================
# generative fx
# ==========================================================================

def _blur_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    r = int(float(p.get("radius", 0.0)))
    if r <= 0:
        return frame
    k = r * 2 + 1
    return cv2.GaussianBlur(frame, (k, k), 0)


register(Effect(
    name="blur", category="fx", doc="gaussian blur",
    params=(Param("radius", NUMBER, 0.0, 0.0, 200.0),),
    ffmpeg=lambda p: f"gblur=sigma={max(0.1, float(p['radius']) / 3.0):.3f}",
    cv2=_blur_cv2,
))


def _bloom_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    thr = int(float(p.get("threshold", 0.7)) * 255)
    amt = float(p.get("amount", 0.5))
    r = max(1, int(float(p.get("radius", 30))))
    if amt <= 0:
        return frame
    grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    _, m = cv2.threshold(grey, thr, 255, cv2.THRESH_BINARY)
    highlights = cv2.bitwise_and(frame, frame, mask=m)
    glow = cv2.GaussianBlur(highlights, (r * 2 + 1, r * 2 + 1), 0)
    return cv2.addWeighted(frame, 1.0, glow, amt, 0)


register(Effect(
    name="bloom", category="fx",
    doc="blur the highlights back over the picture",
    params=(Param("threshold", NUMBER, 0.7, 0.0, 1.0),
            Param("amount", NUMBER, 0.5, 0.0, 3.0),
            Param("radius", NUMBER, 30.0, 1.0, 200.0)),
    ffmpeg=lambda p: (
        f"split[a][b];[b]gblur=sigma={float(p['radius']) / 3.0:.2f}[bl];"
        f"[a][bl]blend=all_mode=screen:all_opacity={float(p['amount']):.3f}"),
    cv2=_bloom_cv2,
))


def _grain_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    amt = float(p.get("amount", 0.0))
    if amt <= 0:
        return frame
    h, w = frame.shape[:2]
    # a fixed seed per size keeps a re-render deterministic, which matters for
    # the conformance tests and for anyone diffing two exports
    rng = np.random.default_rng(_grain_seed(h, w))
    noise = rng.integers(-int(amt * 40), int(amt * 40) + 1, (h, w, 1), dtype=np.int16)
    out = np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return out


def _grain_seed(h: int, w: int) -> int:
    return (h * 73856093) ^ (w * 19349663)


register(Effect(
    name="grain", category="fx", doc="film grain",
    params=(Param("amount", NUMBER, 0.0, 0.0, 1.0),),
    ffmpeg=lambda p: f"noise=alls={int(float(p['amount']) * 40)}:allf=t+u",
    cv2=_grain_cv2,
))


#: Falloff fields are smooth, so they are built small and upscaled. Computed
#: at full 1080x1920 the vignette cost 35 ms/frame - more than every other
#: effect combined - purely in float32 ogrid maths. See VIGNETTE_SCALE.
VIGNETTE_SCALE = 8
_VIGNETTE_CACHE: dict[tuple[int, int], np.ndarray] = {}


def _falloff(h: int, w: int) -> np.ndarray:
    """Squared normalised distance from centre, at reduced resolution."""
    key = (h, w)
    cached = _VIGNETTE_CACHE.get(key)
    if cached is not None:
        return cached
    sh, sw = max(2, h // VIGNETTE_SCALE), max(2, w // VIGNETTE_SCALE)
    yy, xx = np.ogrid[:sh, :sw]
    d = (((yy - sh / 2) / (sh / 2)) ** 2 + ((xx - sw / 2) / (sw / 2)) ** 2)
    d = d.astype(np.float32)
    if len(_VIGNETTE_CACHE) > 8:      # a handful of resolutions, not unbounded
        _VIGNETTE_CACHE.clear()
    _VIGNETTE_CACHE[key] = d
    return d


def _vignette_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    amt = float(p.get("amount", 0.0))
    if amt <= 0:
        return frame
    h, w = frame.shape[:2]
    d = _falloff(h, w)
    lut = (np.clip(1.0 - d * amt, 0.0, 1.0) * 255).astype(np.uint8)
    lut = cv2.resize(lut, (w, h), interpolation=cv2.INTER_LINEAR)
    return cv2.multiply(frame, cv2.merge([lut] * 3), scale=1 / 255.0)


register(Effect(
    name="vignette", category="fx", doc="darken toward the corners",
    params=(Param("amount", NUMBER, 0.0, 0.0, 2.0),),
    ffmpeg=lambda p: f"vignette=PI/{max(1.5, 6.0 - float(p['amount']) * 2):.2f}",
    cv2=_vignette_cv2,
))


def _sharpen_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    amt = float(p.get("amount", 0.0))
    if amt <= 0:
        return frame
    blurred = cv2.GaussianBlur(frame, (0, 0), 3)
    return cv2.addWeighted(frame, 1.0 + amt, blurred, -amt, 0)


register(Effect(
    name="sharpen", category="fx", doc="unsharp mask",
    params=(Param("amount", NUMBER, 0.0, 0.0, 3.0),),
    ffmpeg=lambda p: f"unsharp=5:5:{float(p['amount']):.3f}",
    cv2=_sharpen_cv2,
))


# --------------------------------------------------------------------------
# Lettering: a phrase that arrives out of particles and leaves as particles.
#
# cv2_only, and not reluctantly: there is no ffmpeg filter that scatters a
# rasterised phrase into thousands of independently-delayed motes. Declaring it
# is what stops the two lanes from silently disagreeing.
#
# The rasterised phrase and its particle cloud are CACHED, keyed by everything
# that changes them. Re-rendering the text and re-sampling the cloud every
# frame would dominate the cost of a piece for a result that never varies -
# only `progress` moves.
# --------------------------------------------------------------------------

_LETTER_CACHE: dict[tuple, Any] = {}


def _lettering_cv2(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    from omli.editlab import lettering as _lt

    text = str(p.get("text") or "").strip()
    if not text:
        return frame
    progress = float(p.get("progress", 0.0))
    # Outside its own life the phrase costs nothing. A clip usually outlives
    # the phrase on it, so this is the common case, not an edge case.
    if progress <= 0.0 or progress >= 1.0:
        return frame

    h, w = frame.shape[:2]
    key = (text, w, h, round(float(p.get("size", 0.055)), 4),
           round(float(p.get("y", 0.5)), 4), int(p.get("seed", 0)),
           int(p.get("cell", 3)), round(float(p.get("spread", 46.0)), 2),
           round(float(p.get("rise", 0.55)), 3))
    cloud = _LETTER_CACHE.get(key)
    if cloud is None:
        alpha = _lt.text_alpha(text, w, h, size_frac=float(p.get("size", 0.055)),
                               y_frac=float(p.get("y", 0.5)))
        cloud = _lt.cloud(alpha, cell=int(p.get("cell", 3)),
                          seed=int(p.get("seed", 0)),
                          spread_px=float(p.get("spread", 46.0)),
                          rise=float(p.get("rise", 0.55)))
        _LETTER_CACHE[key] = cloud

    return _lt.draw(frame, cloud, progress,
                    opacity=float(p.get("opacity", 0.9)),
                    shadow=float(p.get("shadow", 0.55)),
                    softness=int(p.get("softness", 3)),
                    emerge_to=float(p.get("emerge_to", 0.30)),
                    hold_to=float(p.get("hold_to", 0.68)),
                    stagger=float(p.get("stagger", 0.55)),
                    cell=int(p.get("cell", 3)))


register(Effect(
    name="lettering", category="text", cv2_only=True,
    doc="a phrase that converges out of particles, holds, then drifts apart",
    params=(
        Param("text", TEXT, ""),
        # The one that animates. Keyframe it 0 -> 1 across the phrase's life.
        Param("progress", NUMBER, 0.0, 0.0, 1.0),
        Param("size", NUMBER, 0.055, 0.01, 0.30),
        Param("y", NUMBER, 0.5, 0.0, 1.0),
        Param("opacity", NUMBER, 0.9, 0.0, 1.0),
        Param("shadow", NUMBER, 0.55, 0.0, 1.0),
        Param("spread", NUMBER, 46.0, 0.0, 400.0),
        Param("rise", NUMBER, 0.55, -2.0, 2.0),
        Param("stagger", NUMBER, 0.55, 0.0, 0.95),
        Param("emerge_to", NUMBER, 0.30, 0.02, 0.9),
        Param("hold_to", NUMBER, 0.68, 0.05, 0.98),
        Param("cell", NUMBER, 3, 1, 12),
        Param("softness", NUMBER, 3, 0, 15),
        Param("seed", NUMBER, 0, 0, 10_000_000),
    ),
    cv2=_lettering_cv2,
))
