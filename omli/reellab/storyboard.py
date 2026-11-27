"""A storyboard is an ordered list of trimmed shots, and its timeline.

Everything here is pure. The storyboard is the artifact a human edits and
approves; the timeline is what render translates to ffmpeg. Keeping them apart
means a bad edit is caught by ``validate`` with a reason attached, before a
single frame is encoded - a 40-minute render that fails on shot 19 is the
outcome this module exists to prevent.

Trim semantics: ``in_s``/``out_s`` are offsets into the SOURCE clip. ``out_s``
of ``None`` means "to the end of the source". A shot that runs past the end of
its source is an error, not a clamp - silently shortening a shot changes the
cut the editor approved.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

#: A transition costs real frames: a crossfade of ``d`` seconds overlaps the
#: two shots, so the reel is ``d`` shorter than the sum of its shots. Timeline
#: math has to account for that or the captions drift late by the accumulated
#: overlap - which is the bug that makes subtitles slide out of sync by the end.
DEFAULT_TRANSITION_S = 0.0

MIN_SHOT_S = 0.20


@dataclass
class Shot:
    """One trimmed piece of one source clip."""

    clip_id: str
    in_s: float = 0.0
    out_s: float | None = None
    look: str = ""
    caption: str = ""
    #: seconds of crossfade INTO this shot from the previous one. Ignored on
    #: the first shot, which has nothing to come from.
    transition_s: float = DEFAULT_TRANSITION_S
    speed: float = 1.0

    def source_span(self, source_duration: float | None) -> float:
        """How much of the source this shot consumes, before speed."""
        end = self.out_s
        if end is None:
            end = source_duration if source_duration else 0.0
        return max(0.0, float(end) - float(self.in_s))

    def output_span(self, source_duration: float | None) -> float:
        """How long this shot runs on the output clock, after speed."""
        span = self.source_span(source_duration)
        rate = self.speed if self.speed and self.speed > 0 else 1.0
        return span / rate


@dataclass
class Storyboard:
    name: str
    shots: list[Shot] = field(default_factory=list)
    #: output format key, resolved against the pack (e.g. "vertical")
    format: str = ""
    look: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["shots"] = [asdict(s) for s in self.shots]
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Storyboard":
        shots = [Shot(**{k: v for k, v in s.items() if k in Shot.__dataclass_fields__})
                 for s in (data.get("shots") or [])]
        return cls(
            name=str(data.get("name") or ""),
            shots=shots,
            format=str(data.get("format") or ""),
            look=str(data.get("look") or ""),
            notes=str(data.get("notes") or ""),
        )


def validate(sb: Storyboard, library: Mapping[str, Any]) -> list[str]:
    """Every reason this storyboard cannot render, as plain sentences.

    ``library`` maps clip_id -> an object with ``duration_s`` and ``exists``.
    An empty list means it will render.
    """
    problems: list[str] = []
    if not sb.shots:
        problems.append("storyboard has no shots")

    for i, shot in enumerate(sb.shots, 1):
        where = f"shot {i} ({shot.clip_id or 'no clip'})"
        clip = library.get(shot.clip_id)
        if clip is None:
            problems.append(f"{where}: not in the clip library")
            continue
        if not getattr(clip, "exists", True):
            problems.append(f"{where}: media file is missing from disk")
            continue

        dur = getattr(clip, "duration_s", None)
        if shot.in_s < 0:
            problems.append(f"{where}: in point is negative")
        if shot.out_s is not None and shot.out_s <= shot.in_s:
            problems.append(f"{where}: out point is not after the in point")
        if dur:
            if shot.in_s >= dur:
                problems.append(
                    f"{where}: in point {shot.in_s:.2f}s is past the end of a "
                    f"{dur:.2f}s clip")
            if shot.out_s is not None and shot.out_s > dur + 0.05:
                problems.append(
                    f"{where}: out point {shot.out_s:.2f}s runs past the end of a "
                    f"{dur:.2f}s clip")
        elif shot.out_s is None:
            problems.append(
                f"{where}: no out point and the library does not know the "
                f"clip's duration")

        if shot.speed <= 0:
            problems.append(f"{where}: speed must be greater than zero")
        span = shot.output_span(dur)
        if span and span < MIN_SHOT_S:
            problems.append(f"{where}: {span:.2f}s is too short to see")

        if i == 1 and shot.transition_s:
            # not fatal, but it means the editor expects something to come from
            problems.append("shot 1 has a transition but nothing precedes it")
        if shot.transition_s < 0:
            problems.append(f"{where}: transition is negative")
        if span and shot.transition_s >= span:
            problems.append(
                f"{where}: a {shot.transition_s:.2f}s transition is longer than "
                f"the {span:.2f}s shot it joins")

    return problems


def build_timeline(sb: Storyboard, library: Mapping[str, Any]) -> dict[str, Any]:
    """Place every shot on the output clock.

    Crossfades overlap, so shot ``i`` starts at the running total MINUS its own
    transition. Captions are timed off this, which is why the overlap has to be
    subtracted here rather than assumed away.
    """
    slots: list[dict[str, Any]] = []
    t = 0.0
    for i, shot in enumerate(sb.shots):
        clip = library.get(shot.clip_id)
        dur = getattr(clip, "duration_s", None) if clip is not None else None
        span = shot.output_span(dur)
        trans = shot.transition_s if i > 0 else 0.0
        start = max(0.0, t - trans)
        slots.append({
            "index": i,
            "clip_id": shot.clip_id,
            "in_s": round(float(shot.in_s), 3),
            "out_s": None if shot.out_s is None else round(float(shot.out_s), 3),
            "speed": shot.speed,
            "look": shot.look or sb.look,
            "caption": shot.caption,
            "transition_s": round(trans, 3),
            "t0": round(start, 3),
            "t1": round(start + span, 3),
            "duration": round(span, 3),
        })
        t = start + span
    return {
        "name": sb.name,
        "format": sb.format,
        "shots": slots,
        "duration_s": round(t, 3),
        "shot_count": len(slots),
    }


def captions(timeline: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Caption cues on the output clock, for burn-in or a sidecar .srt."""
    out = []
    for slot in timeline.get("shots") or []:
        text = str(slot.get("caption") or "").strip()
        if not text:
            continue
        out.append({
            "t0": slot["t0"],
            "t1": slot["t1"],
            "text": text,
        })
    return out
