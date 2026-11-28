"""Named looks and output formats, compiled to an ffmpeg filtergraph.

A "look" is a grade (contrast, saturation, vignette); a "format" is a frame
(size and how a mismatched source is fitted into it). They are separate because
they change for different reasons - a reel is regraded far more often than it
is reframed.

Core ships a small default set so the lab is usable out of the box, but a pack
can define its own and they win. What core will not do is invent a look name at
render time: an unknown look is an error, because silently rendering ungraded
footage looks like the grade did not work rather than like it was not applied.

**Fitting 16:9 into 9:16 is a real choice, not a detail.** A centre crop keeps
the middle third and discards both frame edges, which is wrong for any source
whose subject moves laterally. The default is therefore ``blur`` - the full
wide frame sits over a blurred, zoomed copy of itself - and ``crop`` is opt-in
for sources that are reliably centre-framed.
"""

from __future__ import annotations

from typing import Any, Mapping

#: name -> ffmpeg filter chain applied to the video, in order.
LOOKS: dict[str, list[str]] = {
    "none": [],
    # a light contrast/saturation lift; the house default
    "punch": ["eq=contrast=1.12:saturation=1.18:brightness=0.01"],
    # heavier, for short single-subject cuts
    "punch_hard": ["eq=contrast=1.25:saturation=1.35", "unsharp=5:5:0.6"],
    "bw": ["hue=s=0", "eq=contrast=1.15"],
    "warm": ["colorbalance=rs=0.08:gs=0.02:bs=-0.06", "eq=saturation=1.1"],
    "cool": ["colorbalance=rs=-0.06:gs=0.0:bs=0.09", "eq=saturation=1.05"],
    "vignette": ["vignette=PI/5"],
    "punch_vignette": ["eq=contrast=1.12:saturation=1.18", "vignette=PI/5"],
}

#: name -> (width, height, fit). ``fit`` is "blur", "crop" or "pad".
FORMATS: dict[str, dict[str, Any]] = {
    "vertical": {"w": 1080, "h": 1920, "fit": "blur", "fps": 30},
    "vertical_crop": {"w": 1080, "h": 1920, "fit": "crop", "fps": 30},
    "square": {"w": 1080, "h": 1080, "fit": "blur", "fps": 30},
    "wide": {"w": 1920, "h": 1080, "fit": "pad", "fps": 30},
    "wide_720": {"w": 1280, "h": 720, "fit": "pad", "fps": 30},
}


class UnknownLook(KeyError):
    """A look or format nobody defined. Never guessed at."""


def resolve_look(name: str, pack_looks: Mapping[str, Any] | None = None) -> list[str]:
    """Filter chain for ``name``. Pack definitions win over core defaults."""
    key = (name or "none").strip()
    if pack_looks and key in pack_looks:
        chain = pack_looks[key]
        if isinstance(chain, str):
            return [chain] if chain else []
        return [str(c) for c in (chain or [])]
    if key in LOOKS:
        return list(LOOKS[key])
    raise UnknownLook(
        f"look {key!r} is not defined - known: "
        f"{', '.join(sorted(set(LOOKS) | set(pack_looks or {})))}"
    )


def resolve_format(name: str, pack_formats: Mapping[str, Any] | None = None) -> dict[str, Any]:
    key = (name or "wide_720").strip()
    if pack_formats and key in pack_formats:
        spec = dict(pack_formats[key])
    elif key in FORMATS:
        spec = dict(FORMATS[key])
    else:
        raise UnknownLook(
            f"format {key!r} is not defined - known: "
            f"{', '.join(sorted(set(FORMATS) | set(pack_formats or {})))}"
        )
    spec.setdefault("fit", "blur")
    spec.setdefault("fps", 30)
    return spec


def fit_chain(w: int, h: int, fit: str) -> list[str]:
    """Filters that put an arbitrary source into a ``w`` x ``h`` frame."""
    if fit == "crop":
        # fill the frame, then cut the overflow - loses the frame edges
        return [
            f"scale={w}:{h}:force_original_aspect_ratio=increase",
            f"crop={w}:{h}",
        ]
    if fit == "pad":
        return [
            f"scale={w}:{h}:force_original_aspect_ratio=decrease",
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black",
        ]
    if fit == "blur":
        # the whole wide frame over a blurred fill of itself. Written as a
        # split/overlay so it stays one chain and needs no second input.
        return [
            f"split=2[bg][fg];"
            f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},boxblur=luma_radius=40:luma_power=2[bgb];"
            f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2"
        ]
    raise UnknownLook(f"fit {fit!r} is not one of: blur, crop, pad")


def build_filtergraph(
    *,
    look: str,
    fmt: str,
    speed: float = 1.0,
    pack_looks: Mapping[str, Any] | None = None,
    pack_formats: Mapping[str, Any] | None = None,
) -> str:
    """The per-shot video filtergraph, as one ffmpeg ``-vf`` string.

    Order matters and is deliberate: speed first (it drops or duplicates
    frames, so grading before it wastes work), then the grade, then the fit
    last - fitting first would scale the source up and make every grade
    operate on interpolated pixels.
    """
    spec = resolve_format(fmt, pack_formats)
    chain: list[str] = []

    if speed and speed != 1.0 and speed > 0:
        chain.append(f"setpts={1.0 / speed:.6f}*PTS")

    chain.extend(resolve_look(look, pack_looks))
    chain.extend(fit_chain(int(spec["w"]), int(spec["h"]), str(spec["fit"])))
    chain.append(f"fps={int(spec['fps'])}")
    chain.append("format=yuv420p")
    return ",".join(c for c in chain if c)


def atempo_chain(speed: float) -> list[str]:
    """Audio filters for a speed change.

    ffmpeg's ``atempo`` only accepts 0.5-2.0, so anything outside that range
    has to be applied as a product of several stages. Getting this wrong is
    silent: the audio simply does not change speed and drifts against picture.
    """
    if not speed or speed == 1.0 or speed <= 0:
        return []
    stages: list[float] = []
    remaining = float(speed)
    while remaining > 2.0:
        stages.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        stages.append(0.5)
        remaining /= 0.5
    stages.append(remaining)
    return [f"atempo={s:.6f}" for s in stages]
