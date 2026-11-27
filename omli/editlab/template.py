"""Templates: a project where some clips are replaceable slots.

There is no second file format. A template *is* a project, plus a list of slots
naming which of its clips are meant to be swapped and what belongs in them.
That means any project you like can become a template by marking slots, and a
filled template is just a project again - nothing to convert, nothing to keep
in sync.

Filling is deliberately dumb about taste and careful about fit: a slot declares
what it wants as ordinary field constraints, and candidates are scored on how
well they satisfy them. The analysis sidecar, where present, supplies the
better signals - a slot asking for a 4-second shot prefers a clip with a
4-second uninterrupted run over one that cuts twice in that window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from omli.editlab.document import Clip, Project, Slot


class TemplateError(ValueError):
    pass


@dataclass
class Candidate:
    clip_id: str
    score: float = 0.0
    why: list[str] = field(default_factory=list)
    src_in: float = 0.0


def is_template(proj: Project) -> bool:
    return bool(proj.slots)


def mark(proj: Project, clip_ids: Sequence[str],
         wants: Mapping[str, Mapping[str, Any]] | None = None) -> Project:
    """Turn clips into slots. Any project can become a template."""
    known = {c.id for c in proj.clips}
    missing = [c for c in clip_ids if c not in known]
    if missing:
        raise TemplateError(f"no such clip(s): {', '.join(missing)}")
    wants = wants or {}
    proj.slots = [Slot(clip=cid, wants=dict(wants.get(cid) or {}),
                       label=wants.get(cid, {}).get("label", ""))
                  for cid in clip_ids]
    return proj


def slot_clip(proj: Project, slot: Slot) -> Clip | None:
    for c in proj.clips:
        if c.id == slot.clip:
            return c
    return None


def score(slot: Slot, clip_meta: Mapping[str, Any],
          analysis: Mapping[str, Any] | None,
          need_s: float) -> Candidate:
    """How well one library clip fits one slot. Higher is better.

    Constraints are ordinary equality on manifest fields, so a pack decides
    what "fits" means without core knowing the vocabulary.
    """
    cand = Candidate(clip_id=str(clip_meta.get("clip_id") or ""))
    wants = dict(slot.wants or {})
    wants.pop("label", None)
    min_run = float(wants.pop("min_run_s", 0.0) or 0.0)

    for key, want in wants.items():
        have = str(clip_meta.get(key) or "").strip().lower()
        if isinstance(want, (list, tuple, set)):
            ok = have in {str(w).strip().lower() for w in want}
        else:
            ok = have == str(want).strip().lower()
        if not ok:
            cand.score = -1.0
            cand.why.append(f"{key}={have or 'missing'} does not match {want!r}")
            return cand
        cand.score += 1.0
        cand.why.append(f"{key} matches")

    dur = float(clip_meta.get("duration_s") or 0.0)
    if dur and dur < need_s:
        cand.score = -1.0
        cand.why.append(f"only {dur:.1f}s long, slot needs {need_s:.1f}s")
        return cand

    if analysis:
        # prefer a clip with an uninterrupted run long enough for the slot, and
        # start the shot inside that run rather than at an arbitrary offset
        best = _longest_clean_run(analysis, need_s)
        if best is not None:
            cand.src_in = round(best[0], 2)
            cand.score += 2.0
            cand.why.append(f"clean {best[1]:.1f}s run at {best[0]:.1f}s")
        elif min_run:
            cand.score = -1.0
            cand.why.append(f"no uninterrupted {min_run:.1f}s run")
            return cand
        med = analysis.get("median_shot_s")
        if med and float(med) >= need_s:
            cand.score += 0.5
            cand.why.append("median shot is longer than the slot")

    return cand


def _longest_clean_run(analysis: Mapping[str, Any],
                       need_s: float) -> tuple[float, float] | None:
    """(start, length) of the longest cut-free, black-free, strobe-free run."""
    dur = float(analysis.get("duration_s") or 0.0)
    if dur <= 0:
        return None
    marks = sorted({0.0, dur} | {float(s) for s in (analysis.get("scenes") or [])
                                 if 0 < float(s) < dur})
    bad = [(float(a), float(b)) for a, b in (analysis.get("black") or [])]
    bad += [(float(a), float(b)) for a, b in (analysis.get("bursts") or [])]
    best: tuple[float, float] | None = None
    for a, b in zip(marks, marks[1:]):
        a, b = a + 0.08, b - 0.08          # trim inward off each cut
        if b - a < need_s:
            continue
        if any(not (b <= ba or a >= bb) for ba, bb in bad):
            continue
        if best is None or (b - a) > best[1]:
            best = (a, b - a)
    return best


def fill(proj: Project, library: Mapping[str, Any],
         analysis: Mapping[str, Any] | None = None,
         *, used_once: bool = True) -> tuple[Project, list[str]]:
    """Fill every slot from the library. Returns ``(project, problems)``.

    ``used_once`` stops one clip filling every slot, which is what a naive
    best-match does when one clip happens to score highest everywhere.
    """
    analysis = analysis or {}
    problems: list[str] = []
    taken: set[str] = set()

    for slot in proj.slots:
        clip = slot_clip(proj, slot)
        if clip is None:
            problems.append(f"slot references clip {slot.clip!r}, which does not exist")
            continue
        need = max(0.1, clip.src_span)

        ranked: list[Candidate] = []
        for cid, entry in library.items():
            if used_once and cid in taken:
                continue
            meta = dict(getattr(entry, "meta", {}) or {})
            meta.setdefault("clip_id", cid)
            meta.setdefault("duration_s", getattr(entry, "duration_s", None))
            cand = score(slot, meta, analysis.get(cid), need)
            if cand.score >= 0:
                ranked.append(cand)

        if not ranked:
            problems.append(
                f"slot {slot.clip}: nothing in the library fits "
                f"{slot.wants or 'its constraints'}")
            continue
        ranked.sort(key=lambda c: -c.score)
        pick = ranked[0]
        clip.clip_id = pick.clip_id
        if pick.src_in:
            clip.src_in = pick.src_in
        taken.add(pick.clip_id)

    return proj, problems


def describe(proj: Project) -> list[dict[str, Any]]:
    """What each slot wants and what currently fills it."""
    out = []
    for slot in proj.slots:
        clip = slot_clip(proj, slot)
        out.append({
            "clip": slot.clip,
            "label": slot.label,
            "wants": dict(slot.wants or {}),
            "needs_s": round(clip.src_span, 2) if clip else 0.0,
            "filled_with": clip.clip_id if clip else "",
        })
    return out
