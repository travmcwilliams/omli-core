"""Masks: shapes, roto paths, chroma keys and cached mattes, as one grey plane.

Every mask kind reduces to the same thing - a single-channel uint8 image where
255 means "this pixel belongs to the layer" and 0 means "it does not". That
uniformity is the point: once a chroma key and a drawn ellipse and an AI matte
are all just a grey plane, they compose with each other for free, and the
compositor needs to know about exactly one of them.

Masks combine in document order:

``intersect``  multiply - the default, and what "add a second mask to narrow
               it down" means
``add``        lighten - union of two regions
``subtract``   cut the second out of the first

Geometry is in normalised 0..1 coordinates, not pixels, so a mask drawn against
a 1080x1920 preview still lands correctly when rendered at another size. This
is the bug that otherwise appears only at export.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from omli.editlab import keyframes as kf
from omli.editlab.document import Mask


class MaskError(ValueError):
    pass


FULL, EMPTY = 255, 0

#: Feathering wider than this is done at reduced resolution - see build().
FEATHER_DOWNSCALE_ABOVE = 8.0
FEATHER_SCALE = 4


def _px(points: Sequence[Sequence[float]], w: int, h: int) -> np.ndarray:
    """Normalised points -> integer pixel polygon."""
    return np.array([[int(round(float(x) * w)), int(round(float(y) * h))]
                     for x, y in points], dtype=np.int32)


def _resolve(params: Mapping[str, Any], t: float) -> dict[str, Any]:
    return {k: kf.value_at(v, t) for k, v in params.items()}


def rect(w: int, h: int, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    m = np.zeros((h, w), np.uint8)
    x0 = int(float(p.get("x", 0.25)) * w)
    y0 = int(float(p.get("y", 0.25)) * h)
    x1 = int((float(p.get("x", 0.25)) + float(p.get("w", 0.5))) * w)
    y1 = int((float(p.get("y", 0.25)) + float(p.get("h", 0.5))) * h)
    cv2.rectangle(m, (x0, y0), (x1, y1), FULL, -1)
    return m


def ellipse(w: int, h: int, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    m = np.zeros((h, w), np.uint8)
    cx = int(float(p.get("cx", 0.5)) * w)
    cy = int(float(p.get("cy", 0.5)) * h)
    rx = max(1, int(float(p.get("rx", 0.3)) * w))
    ry = max(1, int(float(p.get("ry", 0.3)) * h))
    cv2.ellipse(m, (cx, cy), (rx, ry), float(p.get("rotate", 0.0)),
                0, 360, FULL, -1)
    return m


def polygon(w: int, h: int, p: Mapping[str, Any]) -> np.ndarray:
    import cv2
    pts = p.get("points") or []
    if len(pts) < 3:
        raise MaskError("a polygon mask needs at least 3 points")
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [_px(pts, w, h)], FULL)
    return m


def bezier(w: int, h: int, p: Mapping[str, Any], samples: int = 16) -> np.ndarray:
    """A roto path: closed cubic bezier through control points.

    Each point is ``[x, y, hx, hy]`` - position plus one outgoing handle, with
    the incoming handle mirrored. One handle rather than two is a deliberate
    limit: it halves the vertex data (roto is already 96% of a heavy document)
    and smooth roto rarely needs broken tangents.
    """
    import cv2
    pts = p.get("path") or p.get("points") or []
    if len(pts) < 2:
        raise MaskError("a bezier mask needs at least 2 points")
    flat: list[tuple[float, float]] = []
    n = len(pts)
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        ax, ay = float(a[0]), float(a[1])
        ahx, ahy = (float(a[2]), float(a[3])) if len(a) >= 4 else (0.0, 0.0)
        bx, by = float(b[0]), float(b[1])
        bhx, bhy = (float(b[2]), float(b[3])) if len(b) >= 4 else (0.0, 0.0)
        c1 = (ax + ahx, ay + ahy)
        c2 = (bx - bhx, by - bhy)      # mirrored incoming handle
        for s in range(samples):
            u = s / samples
            v = 1.0 - u
            flat.append((
                v ** 3 * ax + 3 * v * v * u * c1[0] + 3 * v * u * u * c2[0] + u ** 3 * bx,
                v ** 3 * ay + 3 * v * v * u * c1[1] + 3 * v * u * u * c2[1] + u ** 3 * by,
            ))
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [_px(flat, w, h)], FULL)
    return m


def linear(w: int, h: int, p: Mapping[str, Any]) -> np.ndarray:
    """A linear gradient wipe, angle in degrees, 0 = left-to-right."""
    ang = np.deg2rad(float(p.get("angle", 0.0)))
    pos = float(p.get("position", 0.5))
    soft = max(1e-3, float(p.get("softness", 0.1)))
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u = (xx / max(1, w - 1)) * np.cos(ang) + (yy / max(1, h - 1)) * np.sin(ang)
    g = np.clip((u - (pos - soft / 2)) / soft, 0.0, 1.0)
    return (g * 255).astype(np.uint8)


def radial(w: int, h: int, p: Mapping[str, Any]) -> np.ndarray:
    cx = float(p.get("cx", 0.5)) * w
    cy = float(p.get("cy", 0.5)) * h
    r = max(1.0, float(p.get("radius", 0.4)) * max(w, h))
    soft = max(1e-3, float(p.get("softness", 0.2))) * r
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    g = np.clip((r + soft - d) / soft, 0.0, 1.0)
    return (g * 255).astype(np.uint8)


def chroma(frame: np.ndarray, p: Mapping[str, Any]) -> np.ndarray:
    """Key on colour distance. Returns the FOREGROUND mask (keyed colour = 0).

    Distance is measured in Lab, not RGB: RGB distance treats a dark green and
    a bright green as far apart, so an RGB keyer needs a tolerance wide enough
    to eat the subject's edges. Lab separates lightness from hue, which is the
    whole reason a keyer works on unevenly lit screens.
    """
    import cv2
    key = p.get("key", [0, 255, 0])
    tol = float(p.get("tolerance", 0.25))
    soft = max(1e-3, float(p.get("softness", 0.1)))

    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB).astype(np.int16)
    swatch = np.zeros((1, 1, 3), np.uint8)
    swatch[0, 0] = [int(key[0]), int(key[1]), int(key[2])]
    kl = cv2.cvtColor(swatch, cv2.COLOR_BGR2LAB).astype(np.int16)[0, 0]

    # a and b carry hue; L is weighted down so shadow on the screen still keys
    da = lab[..., 1] - int(kl[1])
    db = lab[..., 2] - int(kl[2])
    dl = (lab[..., 0] - int(kl[0])) * 0.3
    dist = np.sqrt(da * da + db * db + dl * dl) / 255.0

    fg = np.clip((dist - tol) / soft, 0.0, 1.0)
    return (fg * 255).astype(np.uint8)


def load_matte(path: Path, w: int, h: int, frame_index: int) -> np.ndarray:
    """One frame of a cached alpha matte generated by the matting pass.

    Mattes are generated once per clip and cached, so at render time this is a
    file read rather than a model call - which is what makes AI matting cost
    nothing per render.
    """
    import cv2
    f = path / f"{frame_index:06d}.png"
    if not f.exists():
        raise MaskError(f"no cached matte frame at {f}")
    m = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
    if m is None:
        raise MaskError(f"cached matte frame is unreadable: {f}")
    if m.shape[:2] != (h, w):
        m = cv2.resize(m, (w, h), interpolation=cv2.INTER_LINEAR)
    return m


BUILDERS = {
    "rect": rect, "ellipse": ellipse, "polygon": polygon,
    "bezier": bezier, "linear": linear, "radial": radial,
}


def build(mask: Mask, w: int, h: int, t: float, *,
          frame: np.ndarray | None = None,
          matte_root: Path | None = None,
          frame_index: int = 0) -> np.ndarray:
    """One mask -> a single-channel uint8 plane, feathered and inverted."""
    import cv2
    p = _resolve(mask.params, t)

    if mask.kind == "chroma":
        if frame is None:
            raise MaskError("a chroma mask needs the frame it is keying")
        m = chroma(frame, p)
    elif mask.kind == "matte":
        if matte_root is None:
            raise MaskError("a matte mask needs a matte root")
        m = load_matte(matte_root / str(p.get("matte_id")), w, h, frame_index)
    else:
        builder = BUILDERS.get(mask.kind)
        if builder is None:
            raise MaskError(
                f"unknown mask kind {mask.kind!r} - known: "
                f"{', '.join(sorted(list(BUILDERS) + ['chroma', 'matte']))}")
        m = builder(w, h, p)

    feather = float(kf.value_at(mask.feather, t) or 0.0)
    if feather > 0:
        # A wide feather is a low-frequency operation; blurring at full
        # resolution cost 14 ms/frame on a 1080x1920 mask. Below the
        # threshold the downscale would be visible, so it stays exact.
        if feather >= FEATHER_DOWNSCALE_ABOVE:
            sh, sw = max(2, h // FEATHER_SCALE), max(2, w // FEATHER_SCALE)
            small = cv2.resize(m, (sw, sh), interpolation=cv2.INTER_AREA)
            small = cv2.GaussianBlur(small, (0, 0), feather / FEATHER_SCALE)
            m = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
        else:
            m = cv2.GaussianBlur(m, (0, 0), feather)
    if mask.invert:
        m = cv2.bitwise_not(m)
    return m


def combine(planes: Sequence[tuple[np.ndarray, str]]) -> np.ndarray | None:
    """Fold masks together in document order. None when there are none."""
    import cv2
    if not planes:
        return None
    out = planes[0][0]
    for plane, mode in planes[1:]:
        if mode == "add":
            out = cv2.max(out, plane)
        elif mode == "subtract":
            out = cv2.subtract(out, plane)
        else:
            out = cv2.multiply(out, plane, scale=1 / 255.0)
    return out


def for_clip(masks: Sequence[Mask], w: int, h: int, t: float, *,
             frame: np.ndarray | None = None,
             matte_root: Path | None = None,
             frame_index: int = 0) -> np.ndarray | None:
    if not masks:
        return None
    planes = [(build(m, w, h, t, frame=frame, matte_root=matte_root,
                     frame_index=frame_index), m.combine) for m in masks]
    return combine(planes)
