"""Lettering that arrives out of particles and leaves as particles.

One keyframed `progress` (0 -> 1) drives the whole life of a phrase, which is
why this is an EFFECT and not a clip type: `Effect.resolve` already evaluates
keyframes at the frame's time, so the animation comes free from machinery that
exists, and the phrase rides whatever still is underneath it.

    0.00 .. emerge_to   particles converge onto the letterforms, alpha rising
    emerge_to .. hold_to   the phrase is simply there
    hold_to .. 1.00     particles let go and drift apart, alpha falling

WHY PARTICLES AND NOT A FADE. A fade moves every pixel together, which reads as
a slide. Letters that assemble and then come apart read as something settling
and then being released, and on an ambient piece that is the whole gesture. The
cost is that this can never be an ffmpeg filter, so it is cv2_only and declared
as such rather than discovered at render time.

DETERMINISM IS LOAD-BEARING. Each particle's scatter direction, distance and
delay come from a hash of its own cell coordinates and the phrase seed - never
from a live RNG. A particle that picked a fresh random direction every frame
would not drift, it would boil.

PER-PARTICLE DELAY IS WHAT MAKES IT GENTLE. With every particle moving on the
same schedule the phrase snaps; staggering them across a fraction of the phase
makes it settle. `stagger` is that fraction.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from omli.editlab.text import FONT_FALLBACKS


class LetteringError(ValueError):
    pass


def font_path(preferred: str = "") -> str:
    """A real font file, or "". Windows has no fontconfig, so this must be a
    path rather than a family name."""
    if preferred and Path(preferred).exists():
        return preferred
    for c in FONT_FALLBACKS:
        if Path(c).exists():
            return c
    return ""


def _ease(x: float) -> float:
    """Smoothstep. Nothing here should start or stop abruptly."""
    x = max(0.0, min(1.0, float(x)))
    return x * x * (3.0 - 2.0 * x)


def text_alpha(text: str, width: int, height: int, *, size_frac: float = 0.055,
               y_frac: float = 0.5, font: str = "", line_gap: float = 1.5,
               max_width_frac: float = 0.74) -> np.ndarray:
    """Render `text` to a float alpha map, wrapped to fit. HxW, 0..1.

    Rendered ONCE per phrase and then sampled; re-rasterising per frame would
    dominate the cost for a result that never changes.
    """
    from PIL import Image, ImageDraw, ImageFont

    path = font_path(font)
    if not path:
        raise LetteringError("no usable font file found - see text.FONT_FALLBACKS")
    px = max(8, int(round(height * float(size_frac))))
    face = ImageFont.truetype(path, px)

    limit = int(width * float(max_width_frac))
    words, lines, cur = str(text).split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if face.getbbox(trial)[2] <= limit or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)

    img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(img)
    step = int(px * float(line_gap))
    total = step * len(lines)
    top = int(height * float(y_frac) - total / 2.0)
    for i, line in enumerate(lines):
        bb = face.getbbox(line)
        x = int((width - (bb[2] - bb[0])) / 2.0) - bb[0]
        draw.text((x, top + i * step), line, font=face, fill=255)
    return np.asarray(img, dtype=np.float32) / 255.0


@dataclass
class Cloud:
    """Particles sampled off a phrase, with their fixed random character."""

    x: np.ndarray            # target column, float
    y: np.ndarray            # target row, float
    weight: np.ndarray       # 0..1 coverage of that cell
    dx: np.ndarray           # unit scatter direction
    dy: np.ndarray
    dist: np.ndarray         # how far this one travels, in px
    delay: np.ndarray        # 0..1 position within the stagger window

    def __len__(self) -> int:
        return int(self.x.size)


def _rand(seed: int, n: int, salt: str) -> np.ndarray:
    """Deterministic uniforms. Seeded from the phrase, never from the clock."""
    h = hashlib.blake2b(f"{seed}:{salt}".encode("utf-8"), digest_size=8).digest()
    return np.random.default_rng(int.from_bytes(h, "big")).random(n)


def cloud(alpha: np.ndarray, *, cell: int = 3, seed: int = 0,
          spread_px: float = 46.0, rise: float = 0.55) -> Cloud:
    """Sample a rendered phrase into particles, one per `cell` block.

    `rise` biases the scatter upward so the phrase lifts rather than falls -
    letters sinking reads as failure, letters rising reads as release.
    """
    h, w = alpha.shape
    ch, cw = h // cell, w // cell
    block = alpha[:ch * cell, :cw * cell].reshape(ch, cell, cw, cell).mean(axis=(1, 3))
    ys, xs = np.nonzero(block > 0.06)
    if ys.size == 0:
        raise LetteringError("the rendered phrase is empty - nothing to scatter")

    n = ys.size
    ang = _rand(seed, n, "ang") * 2.0 * np.pi
    dx = np.cos(ang)
    dy = np.sin(ang) - float(rise)            # bias up (negative is up)
    norm = np.maximum(1e-6, np.hypot(dx, dy))
    return Cloud(
        x=(xs * cell + cell / 2.0).astype(np.float32),
        y=(ys * cell + cell / 2.0).astype(np.float32),
        weight=block[ys, xs].astype(np.float32),
        dx=(dx / norm).astype(np.float32),
        dy=(dy / norm).astype(np.float32),
        dist=(spread_px * (0.35 + 0.65 * _rand(seed, n, "dist"))).astype(np.float32),
        delay=_rand(seed, n, "delay").astype(np.float32),
    )


def phase(progress: float, *, emerge_to: float, hold_to: float) -> tuple[str, float]:
    """Which part of the life this is, and how far through that part.

    Returned as a name rather than a number so a caller cannot accidentally
    interpolate across a boundary.
    """
    p = max(0.0, min(1.0, float(progress)))
    if p < emerge_to:
        return "emerge", (p / emerge_to if emerge_to > 0 else 1.0)
    if p < hold_to:
        return "hold", 1.0
    span = 1.0 - hold_to
    return "scatter", ((p - hold_to) / span if span > 0 else 1.0)


def _staggered(local: float, delay: np.ndarray, stagger: float) -> np.ndarray:
    """Per-particle progress: each starts at its own moment inside the window."""
    stagger = max(0.0, min(0.95, float(stagger)))
    start = delay * stagger
    span = max(1e-6, 1.0 - stagger)
    return np.clip((local - start) / span, 0.0, 1.0)


def _smooth(x: np.ndarray) -> np.ndarray:
    return x * x * (3.0 - 2.0 * x)


def field(cl: Cloud, shape: tuple[int, int], progress: float, *,
          emerge_to: float = 0.30, hold_to: float = 0.68,
          stagger: float = 0.55, cell: int = 3) -> np.ndarray:
    """The phrase's coverage this frame, as HxW float 0..1."""
    h, w = shape
    name, local = phase(progress, emerge_to=emerge_to, hold_to=hold_to)

    if name == "hold":
        off, alpha = 0.0, 1.0
        px, py = cl.x, cl.y
        a = cl.weight
    else:
        s = _smooth(_staggered(local, cl.delay, stagger))
        if name == "emerge":
            # Far -> home, transparent -> solid.
            off, a = (1.0 - s), cl.weight * s
        else:
            # Home -> far, solid -> gone.
            off, a = s, cl.weight * (1.0 - s)
        px = cl.x + cl.dx * cl.dist * off
        py = cl.y + cl.dy * cl.dist * off

    xi = np.rint(px).astype(np.int32)
    yi = np.rint(py).astype(np.int32)
    keep = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h) & (a > 0.002)
    out = np.zeros((h, w), dtype=np.float32)
    if not keep.any():
        return out
    # Scatter-add: two particles landing in one pixel should read brighter,
    # which is what makes the letterforms solidify as they converge.
    np.add.at(out, (yi[keep], xi[keep]), a[keep])
    return np.clip(out, 0.0, 1.0)


def draw(frame_bgr: np.ndarray, cl: Cloud, progress: float, *,
         color: tuple[int, int, int] = (255, 255, 255), opacity: float = 0.9,
         softness: int = 3, shadow: float = 0.55, cell: int = 3,
         **kw: Any) -> np.ndarray:
    """Composite the phrase over a frame. Returns a new frame."""
    import cv2

    h, w = frame_bgr.shape[:2]
    cov = field(cl, (h, w), progress, cell=cell, **kw)

    # EACH PARTICLE OWNS A CELL, NOT A PIXEL. The cloud samples one particle
    # per cell*cell block, so scattering its coverage into a single pixel threw
    # away 8 pixels in 9 and the phrase came out too faint to read. Dilating by
    # the cell size gives every particle back its footprint; max-dilation keeps
    # a solid stroke solid instead of summing into blown-out speckle.
    if cell > 1:
        cov = cv2.dilate(cov, np.ones((int(cell), int(cell)), np.uint8))
    if softness > 0:
        k = int(softness) * 2 + 1
        # Blur AFTER spreading, so isolated motes are soft rather than single
        # hard pixels that alias into sparkle as they drift.
        cov = cv2.GaussianBlur(cov, (k, k), 0)

    out = frame_bgr.astype(np.float32)

    # A DARK HALO, because one colour cannot read on every scene. This piece
    # runs from a pale dawn sky to near-black night; white lettering vanishes
    # into the first and needs nothing on the last. A soft dark backing sits
    # under the glyphs and makes the same colour legible on both without
    # drawing a box anyone would notice.
    if shadow > 0:
        halo = cv2.GaussianBlur(cov, (0, 0), max(3.0, float(softness) * 3.0))
        a_h = np.clip(halo * float(shadow), 0.0, 1.0)[..., None]
        out *= (1.0 - a_h)

    a = np.clip(cov * float(opacity), 0.0, 1.0)[..., None]
    tint = np.array(color, dtype=np.float32).reshape(1, 1, 3)
    out = out * (1.0 - a) + tint * a
    return np.clip(out, 0, 255).astype(np.uint8)
