"""Read a clip library manifest into shots you can storyboard against.

The manifest is JSONL, one object per available clip. The only fields core
insists on are an id and a path; everything else is carried through untouched
as ``meta`` so a pack can filter and label on domain fields core knows nothing
about.

A clip whose file has gone missing is reported, never silently dropped - a
storyboard that references it will fail validation with a reason rather than
rendering a black gap.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class Clip:
    """One source clip available to cut from."""

    clip_id: str
    path: Path
    duration_s: float | None = None
    label: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def exists(self) -> bool:
        return self.path.exists() and self.path.stat().st_size > 0


def _coerce_duration(value: Any) -> float | None:
    try:
        d = float(value)
    except (TypeError, ValueError):
        return None
    return d if d > 0 else None


def load_library(
    manifest: Path,
    *,
    id_field: str = "clip_id",
    path_field: str = "path",
    duration_field: str = "duration_s",
    label_field: str = "title",
) -> list[Clip]:
    """Parse a JSONL manifest. Field names are pack-configurable on purpose.

    A manifest written by a different producer is a rename away from working,
    which is cheaper than making every producer agree on core's vocabulary.
    """
    if not manifest.exists():
        return []
    clips: list[Clip] = []
    seen: set[str] = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        clip_id = str(rec.get(id_field) or "").strip()
        raw_path = str(rec.get(path_field) or "").strip()
        if not clip_id or not raw_path:
            continue
        if clip_id in seen:
            # the manifest is append-only, so a re-fetch writes a second line;
            # last one wins, because it describes the file actually on disk
            clips = [c for c in clips if c.clip_id != clip_id]
        seen.add(clip_id)
        clips.append(Clip(
            clip_id=clip_id,
            path=Path(raw_path),
            duration_s=_coerce_duration(rec.get(duration_field)),
            label=str(rec.get(label_field) or ""),
            meta=rec,
        ))
    return clips


def index(clips: Iterable[Clip]) -> dict[str, Clip]:
    return {c.clip_id: c for c in clips}


def filter_by(clips: Iterable[Clip], **equals: Any) -> list[Clip]:
    """Keep clips whose ``meta`` matches every given field.

    Values compare as lower-cased strings so a pack can say ``subject="goal"``
    without caring how the producer cased it. A field the manifest does not
    carry matches nothing, rather than matching everything.
    """
    out = []
    for c in clips:
        ok = True
        for key, want in equals.items():
            if key not in c.meta:
                ok = False
                break
            have = str(c.meta.get(key) or "").strip().lower()
            if isinstance(want, (list, tuple, set)):
                if have not in {str(w).strip().lower() for w in want}:
                    ok = False
                    break
            elif have != str(want).strip().lower():
                ok = False
                break
        if ok:
            out.append(c)
    return out


def missing(clips: Iterable[Clip]) -> list[str]:
    """Ids whose media is not on disk. Reported, never silently dropped."""
    return [c.clip_id for c in clips if not c.exists]
