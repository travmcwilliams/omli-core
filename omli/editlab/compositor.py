"""Composite one output frame from the layer stack. The cv2 lane.

**uint8 SIMD only.** Measured on this machine at 1080x1920 with a per-pixel
mask and a grade: cv2 uint8 runs 90.8 fps, the equivalent float32 numpy runs
7.7-12.1 fps. Same output, 12x the time. Every operation here therefore stays
in uint8 through cv2 primitives, and a test asserts the hot path never converts
to float32.

The stack is composited bottom-up: each layer is drawn, masked, and blended
onto the accumulator. Free-floating fx spans are applied to the accumulator
after the layers beneath them, which is what "applies to whatever is below"
means concretely.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np

from omli.editlab import effects as fx
from omli.editlab import keyframes as kf
from omli.editlab import masks as mk
from omli.editlab.document import Clip, Project

#: Blur-fill sigma for fit(). Shared with engine.fit_filter's gblur so the two
#: render lanes fill the frame identically - they did not on the first build.
BLUR_SIGMA = 27.0

#: Blur the fill at 1/N resolution then upscale. See fit().
BLUR_DOWNSCALE = 8

#: name -> (dst, src) -> blended. All uint8.
BLEND_MODES: dict[str, Callable[[np.ndarray, np.ndarray], np.ndarray]] = {}


def _blend(name: str):
    def wrap(fn):
        BLEND_MODES[name] = fn
        return fn
    return wrap


@_blend("normal")
def _normal(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    return src


@_blend("screen")
def _screen(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    # 255 - (255-a)(255-b)/255, done entirely in uint8
    return cv2.bitwise_not(cv2.multiply(cv2.bitwise_not(dst),
                                        cv2.bitwise_not(src), scale=1 / 255.0))


@_blend("multiply")
def _multiply(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    return cv2.multiply(dst, src, scale=1 / 255.0)


@_blend("add")
def _add(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    return cv2.add(dst, src)


@_blend("lighten")
def _lighten(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    return cv2.max(dst, src)


@_blend("darken")
def _darken(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    return cv2.min(dst, src)


@_blend("overlay")
def _overlay(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    import cv2
    # multiply where dst < 128, screen where it is above; branchless via mask
    mul = cv2.multiply(dst, src, scale=2 / 255.0)
    scr = cv2.bitwise_not(cv2.multiply(cv2.bitwise_not(dst),
                                       cv2.bitwise_not(src), scale=2 / 255.0))
    sel = cv2.compare(dst, 128, cv2.CMP_GE)
    return cv2.bitwise_or(cv2.bitwise_and(scr, sel),
                          cv2.bitwise_and(mul, cv2.bitwise_not(sel)))


class CompositeError(RuntimeError):
    pass


def blend(dst: np.ndarray, src: np.ndarray, mode: str) -> np.ndarray:
    fn = BLEND_MODES.get(mode or "normal")
    if fn is None:
        raise CompositeError(
            f"unknown blend mode {mode!r} - known: {', '.join(sorted(BLEND_MODES))}")
    return fn(dst, src)


def apply_alpha(dst: np.ndarray, src: np.ndarray,
                mask: np.ndarray | None, opacity: float) -> np.ndarray:
    """Mix ``src`` over ``dst`` through ``mask`` scaled by ``opacity``.

    A None mask with full opacity is a straight replace, which skips the
    arithmetic entirely - the common case for a full-frame clip.
    """
    import cv2
    o = max(0.0, min(1.0, float(opacity) / 100.0))
    if mask is None:
        if o >= 1.0:
            return src
        return cv2.addWeighted(dst, 1.0 - o, src, o, 0)

    a = mask if o >= 1.0 else cv2.convertScaleAbs(mask, alpha=o)
    a3 = cv2.merge([a, a, a])
    inv = cv2.bitwise_not(a3)
    return cv2.add(cv2.multiply(dst, inv, scale=1 / 255.0),
                   cv2.multiply(src, a3, scale=1 / 255.0))


def apply_effects(frame: np.ndarray, refs, t: float) -> np.ndarray:
    """Run a clip's effect chain in order."""
    out = frame
    for ref in refs:
        if not ref.enabled:
            continue
        effect = fx.get(ref.name)
        params = effect.resolve(ref.params, t)
        out = effect.cv2(out, params)
    return out


def fit(frame: np.ndarray, w: int, h: int, mode: str = "blur") -> np.ndarray:
    """Put an arbitrary source into the output frame.

    ``blur`` is the default for the same reason it is in Reel Lab: a centre
    crop keeps the middle third and throws away both frame edges, which is
    wrong for any source whose subject moves laterally.
    """
    import cv2
    fh, fw = frame.shape[:2]
    if (fw, fh) == (w, h):
        return frame
    if mode == "crop":
        s = max(w / fw, h / fh)
        r = cv2.resize(frame, (max(1, int(fw * s)), max(1, int(fh * s))))
        y = (r.shape[0] - h) // 2
        x = (r.shape[1] - w) // 2
        return r[y:y + h, x:x + w]

    s = min(w / fw, h / fh)
    nw, nh = max(1, int(fw * s)), max(1, int(fh * s))
    small = cv2.resize(frame, (nw, nh))
    if mode == "pad":
        out = np.zeros((h, w, 3), np.uint8)
    else:
        # Blur small, then upscale. A sigma-27 gaussian on a full 1080x1920
        # frame needs a ~163px kernel and costs more than the entire rest of
        # the composite - it took the lane from 1.18x realtime to 0.26x.
        # Downscaling by 8 first makes the same visual result ~60x cheaper,
        # and a blur that heavy has no detail left for the upscale to lose.
        sb = max(w / fw, h / fh)
        big = cv2.resize(frame, (max(1, int(fw * sb)), max(1, int(fh * sb))))
        y = (big.shape[0] - h) // 2
        x = (big.shape[1] - w) // 2
        crop = big[y:y + h, x:x + w]
        sw, sh = max(1, w // BLUR_DOWNSCALE), max(1, h // BLUR_DOWNSCALE)
        tiny = cv2.resize(crop, (sw, sh), interpolation=cv2.INTER_AREA)
        tiny = cv2.GaussianBlur(tiny, (0, 0), BLUR_SIGMA / BLUR_DOWNSCALE)
        out = cv2.resize(tiny, (w, h), interpolation=cv2.INTER_LINEAR)
    y, x = (h - nh) // 2, (w - nw) // 2
    out[y:y + nh, x:x + nw] = small
    return out


def transition_shape(kind: str, p: float) -> dict[str, float]:
    """What a transition does at progress ``p`` (0 = start, 1 = complete).

    Every kind dissolves underneath - ``mix`` is the incoming clip's opacity -
    so a transition is always a valid cross-fade first and the extra treatment
    is applied on top. That ordering is why an unknown kind can degrade to a
    plain dissolve rather than to a gap.

    ``bump`` peaks at the midpoint, which is where a flash or a whip belongs:
    the moment neither shot is legible is the moment to hide the join.
    """
    p = max(0.0, min(1.0, float(p)))
    bump = 1.0 - abs(p * 2.0 - 1.0)          # 0 -> 1 -> 0
    out = {"mix": p, "flash": 0.0, "blur": 0.0, "scale": 1.0, "shift": 0.0}
    if kind == "flash":
        out["flash"] = bump
    elif kind == "whip":
        out["blur"] = bump * 40.0
    elif kind == "zoom":
        # the incoming shot arrives slightly large and settles
        out["scale"] = 1.0 + (1.0 - p) * 0.18
    elif kind == "glitch":
        out["shift"] = bump * 0.03
        out["flash"] = bump * 0.25
    return out


def apply_transition(frame: np.ndarray, kind: str, p: float) -> np.ndarray:
    """Treat the INCOMING frame for its transition. Cheap, uint8 throughout."""
    import cv2
    shape = transition_shape(kind, p)
    out = frame
    if shape["scale"] != 1.0:
        h, w = out.shape[:2]
        m = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), 0.0, shape["scale"])
        out = cv2.warpAffine(out, m, (w, h), flags=cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_REPLICATE)
    if shape["blur"] > 1.0:
        # directional, and blurred small then upscaled - a wide blur at full
        # resolution costs more than the rest of the composite put together
        k = max(3, int(shape["blur"]) | 1)
        small = cv2.resize(out, (max(2, out.shape[1] // 4), max(2, out.shape[0] // 4)),
                           interpolation=cv2.INTER_AREA)
        small = cv2.blur(small, (max(3, k // 2) | 1, 1))
        out = cv2.resize(small, (out.shape[1], out.shape[0]),
                         interpolation=cv2.INTER_LINEAR)
    if shape["shift"] > 0.0:
        h, w = out.shape[:2]
        dx = int(shape["shift"] * w)
        if dx:
            b, g, r = cv2.split(out)
            b = np.roll(b, dx, axis=1)
            r = np.roll(r, -dx, axis=1)
            out = cv2.merge([b, g, r])
    if shape["flash"] > 0.0:
        out = cv2.convertScaleAbs(out, alpha=1.0, beta=180.0 * shape["flash"])
    return out


def composite_frame(
    proj: Project,
    t: float,
    sources: Mapping[str, np.ndarray],
    *,
    frame_index: int = 0,
    matte_root: Path | None = None,
    fit_mode: str = "blur",
) -> np.ndarray:
    """One output frame.

    ``sources`` maps clip.id -> the decoded source frame for this instant,
    already fetched by the caller. Keeping decode out of here is what makes
    the compositor pure enough to unit-test without a codec.
    """
    import cv2
    w, h = proj.resolution
    out = np.zeros((h, w, 3), np.uint8)

    order = {l.id: l for l in proj.layers}
    live = proj.clips_at(t)

    for clip in live:
        lay = order.get(clip.layer)
        if lay is None or lay.muted:
            continue
        src = sources.get(clip.id)
        if src is None:
            continue

        frame = fit(src, w, h, fit_mode)
        frame = apply_effects(frame, clip.effects, t)

        mask = mk.for_clip(clip.masks, w, h, t, frame=frame,
                           matte_root=matte_root, frame_index=frame_index)

        # a transition fades this clip in over whatever is already composited
        opacity = float(kf.value_at(clip.opacity, t) or 0.0)
        opacity *= float(kf.value_at(lay.opacity, t) or 0.0) / 100.0
        if clip.transition_s > 0:
            into = float(t) - float(clip.t0)
            if into < clip.transition_s:
                p = max(0.0, into / clip.transition_s)
                frame = apply_transition(frame, clip.transition_kind or "dissolve", p)
                opacity *= transition_shape(clip.transition_kind or "dissolve", p)["mix"]

        blended = blend(out, frame, clip.blend or lay.blend or "normal")
        out = apply_alpha(out, blended, mask, opacity)

    for span in proj.fx_at(t):
        effect = fx.get(span.name)
        out = effect.cv2(out, effect.resolve(span.params, t))

    return out
