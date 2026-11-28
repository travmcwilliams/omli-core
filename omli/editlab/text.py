"""Text on frames: titles, captions, and per-word kinetic styling.

Two lanes again, and this one is the hardest to keep in step because ffmpeg's
``drawtext`` and OpenCV's ``putText`` are different renderers with different
metrics. The rule adopted here: **anything with per-word timing is cv2_only.**
A karaoke caption would need one drawtext per word with its own enable
expression, and the two lanes' font metrics would place them differently -
better to declare the limitation than to ship a subtle mismatch.

Plain, static text renders in both lanes and is conformance-tested.

Windows has no fontconfig, so drawtext without an explicit ``fontfile`` fails
the whole render with "Cannot load default config file". Both lanes therefore
resolve a real font file up front.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

#: First present wins. Bold faces first - captions are read at a glance.
FONT_FALLBACKS = (
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/verdanab.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


class TextError(ValueError):
    pass


def default_font() -> str:
    for c in FONT_FALLBACKS:
        if Path(c).exists():
            return c
    return ""


@dataclass
class Word:
    text: str
    t0: float
    t1: float


@dataclass
class Cue:
    """One caption: its words, when it shows, and how it is styled."""
    text: str = ""
    t0: float = 0.0
    t1: float = 0.0
    words: list[Word] = field(default_factory=list)
    style: dict[str, Any] = field(default_factory=dict)

    def active_word(self, t: float) -> int:
        for i, w in enumerate(self.words):
            if w.t0 <= t < w.t1:
                return i
        return -1


DEFAULT_STYLE: dict[str, Any] = {
    "size": 0.045,          # fraction of frame HEIGHT, so it scales with format
    "color": [255, 255, 255],
    "box": True,
    "box_color": [0, 0, 0],
    "box_alpha": 0.45,
    "pad": 18,
    "y": 0.86,              # fraction of height, baseline anchor
    "align": "center",
    "highlight": [80, 220, 255],   # BGR, the per-word active colour
    "mode": "plain",        # plain | highlight | pop | typewriter
}


def resolve_style(style: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_STYLE)
    out.update(dict(style or {}))
    return out


def _scale_for(h: int, style: Mapping[str, Any]) -> float:
    """cv2's putText scale is in arbitrary units; calibrate against height."""
    import cv2
    target_px = max(8.0, float(style["size"]) * h)
    base = cv2.getTextSize("Ag", cv2.FONT_HERSHEY_SIMPLEX, 1.0, 2)[0][1]
    return target_px / max(1.0, base)


def measure(text: str, w: int, h: int, style: Mapping[str, Any]) -> tuple[int, int]:
    import cv2
    scale = _scale_for(h, style)
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
    return tw, th


def draw(frame: np.ndarray, cue: Cue, t: float,
         style: Mapping[str, Any] | None = None) -> np.ndarray:
    """Burn one cue onto a frame. The cv2 lane.

    Word-level modes draw the line word by word so the active word can be
    coloured or scaled independently; plain mode draws it in one call.
    """
    import cv2
    st = resolve_style(style or cue.style)
    if not (cue.t0 <= t < cue.t1):
        return frame
    h, w = frame.shape[:2]
    scale = _scale_for(h, st)
    thick = max(1, int(round(scale * 2)))
    font = cv2.FONT_HERSHEY_SIMPLEX

    words = cue.words or [Word(cue.text, cue.t0, cue.t1)]
    mode = str(st["mode"])
    if mode == "typewriter":
        shown = [x for x in words if x.t0 <= t]
        if not shown:
            return frame
        words = shown

    parts = [x.text for x in words]
    gap = cv2.getTextSize(" ", font, scale, thick)[0][0]
    widths = [cv2.getTextSize(p, font, scale, thick)[0][0] for p in parts]
    total = sum(widths) + gap * max(0, len(parts) - 1)
    (_, th), base = cv2.getTextSize("Ag", font, scale, thick)

    y = int(float(st["y"]) * h)
    if str(st["align"]) == "left":
        x = int(0.06 * w)
    elif str(st["align"]) == "right":
        x = w - int(0.06 * w) - total
    else:
        x = (w - total) // 2

    if st.get("box"):
        pad = int(st["pad"])
        a = float(st["box_alpha"])
        x0, y0 = max(0, x - pad), max(0, y - th - pad)
        x1, y1 = min(w, x + total + pad), min(h, y + base + pad)
        if x1 > x0 and y1 > y0:
            roi = frame[y0:y1, x0:x1]
            col = np.full_like(roi, np.array(st["box_color"], np.uint8))
            frame = frame.copy()
            frame[y0:y1, x0:x1] = cv2.addWeighted(roi, 1.0 - a, col, a, 0)

    active = cue.active_word(t) if cue.words else -1
    cx = x
    for i, (part, pw) in enumerate(zip(parts, widths)):
        colour = tuple(int(v) for v in st["color"])
        s = scale
        if mode in ("highlight", "pop") and i == active:
            colour = tuple(int(v) for v in st["highlight"])
            if mode == "pop":
                s = scale * 1.12
        cv2.putText(frame, part, (cx, y), font, s, colour, thick, cv2.LINE_AA)
        cx += pw + gap
    return frame


def _escape(text: str) -> str:
    """drawtext's parser breaks on these five characters."""
    out = text.replace("\\", "\\\\").replace(":", r"\:").replace("'", r"\'")
    return out.replace("%", r"\%").replace(",", r"\,")


def ffmpeg_drawtext(cue: Cue, w: int, h: int,
                    style: Mapping[str, Any] | None = None) -> str:
    """The ffmpeg lane, for plain (non-word-timed) text only."""
    st = resolve_style(style or cue.style)
    if cue.words and str(st["mode"]) != "plain":
        raise TextError(
            "per-word caption modes are cv2-only; ffmpeg would place words by "
            "different font metrics and the two lanes would disagree")
    font = st.get("fontfile") or default_font()
    if not font:
        raise TextError("no usable font file found for drawtext")
    size = int(max(8, float(st["size"]) * h))
    col = st["color"]
    hexc = "0x%02X%02X%02X" % (int(col[2]), int(col[1]), int(col[0]))  # BGR->RGB
    box = st["box_color"]
    boxhex = "0x%02X%02X%02X" % (int(box[2]), int(box[1]), int(box[0]))
    safe_font = str(font).replace("\\", "/").replace(":", r"\:")
    parts = [
        f"fontfile='{safe_font}'",
        f"text='{_escape(cue.text)}'",
        f"fontsize={size}",
        f"fontcolor={hexc}",
        f"x=(w-text_w)/2",
        f"y={float(st['y']):.4f}*h-text_h",
        f"enable='between(t,{cue.t0:.3f},{cue.t1:.3f})'",
    ]
    if st.get("box"):
        parts += [f"box=1", f"boxcolor={boxhex}@{float(st['box_alpha']):.2f}",
                  f"boxborderw={int(st['pad'])}"]
    return "drawtext=" + ":".join(parts)


#: Clip captions are labels ("who is this"); transcript captions are speech.
#: They serve different purposes and must not share a baseline, or a clip that
#: has both draws them on top of each other - which is what happened first try.
LABEL_Y = 0.76


def cues_from_clips(proj) -> list[Cue]:
    """Every clip caption as a cue on the output clock, on the label row."""
    out = []
    for c in proj.clips:
        text = (c.caption or "").strip()
        if text:
            out.append(Cue(text=text, t0=float(c.t0), t1=float(c.t1),
                           style={"y": LABEL_Y, "mode": "plain"}))
    return out


#: An authored script line sits above the label row, which sits above speech.
#: Three rows, three purposes, none of them overlapping.
SCRIPT_Y = 0.62


def cues_from_script(proj) -> list[Cue]:
    """The project's authored subtitle script.

    Distinct from clip captions (labels) and from transcribed speech: this is
    written by a human about the edit as a whole, so it lives on the project
    and gets its own row.
    """
    out = []
    for row in (getattr(proj, "script", None) or []):
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        style = {"y": SCRIPT_Y, "mode": "plain"}
        style.update({k: v for k, v in row.items()
                      if k not in ("t0", "t1", "text")})
        out.append(Cue(text=text, t0=float(row.get("t0") or 0.0),
                       t1=float(row.get("t1") or 0.0), style=style))
    return out


def order(cues: Sequence[Cue]) -> list[Cue]:
    """Chronological. An out-of-order SRT is invalid to most players."""
    return sorted(cues, key=lambda c: (c.t0, c.t1))


def words_to_cues(words: Sequence[Word], *, max_words: int = 5,
                  max_gap_s: float = 0.6, style: Mapping[str, Any] | None = None
                  ) -> list[Cue]:
    """Group transcribed words into readable caption lines.

    Breaks on a pause as well as on a word count: a line that runs across a
    natural gap in speech reads as one thought when it was two.
    """
    cues: list[Cue] = []
    cur: list[Word] = []
    for wd in words:
        if cur and (len(cur) >= max_words or wd.t0 - cur[-1].t1 > max_gap_s):
            cues.append(Cue(text=" ".join(x.text for x in cur),
                            t0=cur[0].t0, t1=cur[-1].t1,
                            words=list(cur), style=dict(style or {})))
            cur = []
        cur.append(wd)
    if cur:
        cues.append(Cue(text=" ".join(x.text for x in cur),
                        t0=cur[0].t0, t1=cur[-1].t1,
                        words=list(cur), style=dict(style or {})))
    return cues


def to_srt(cues: Sequence[Cue]) -> str:
    """A sidecar subtitle track, for platforms that want one."""
    def stamp(s: float) -> str:
        ms = int(round(s * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        sec, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"
    out = []
    for i, c in enumerate(order(cues), 1):
        out.append(f"{i}\n{stamp(c.t0)} --> {stamp(c.t1)}\n{c.text}\n")
    return "\n".join(out)
