"""Comms desk persona — pack-loaded face for the /comms surface.

The character (name, voice, skills) lives in ``packs/comms_desk.yaml``. This module owns
structure only: load, validate loudly, and assemble a live snapshot the GUI can render
without inventing a second source of truth for pending sends or pending questions.

Not an ``employees.yaml`` engine binding. The desk is a surface persona; coding agents that
need a comms-shaped brief hire a roster employee and cite this pack's voice, they do not
hardcode Wire's name in ``omli/``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_PACK = _REPO / "packs" / "comms_desk.yaml"

_REQUIRED_PERSONA = (
    "id", "name", "short_name", "role", "title_line", "tagline",
    "temperament", "backstory", "physical_description", "accent", "emoji",
    "voice", "skills", "panels",
)


class DeskPackError(ValueError):
    """The desk pack is malformed. Raised loudly — a silent default persona is a silent lie."""


@dataclass(frozen=True)
class DeskPersona:
    """Validated desk face from the pack (presentation only)."""

    id: str
    name: str
    short_name: str
    role: str
    title_line: str
    tagline: str
    temperament: str
    backstory: str
    physical_description: str
    accent: str
    emoji: str
    voice: Mapping[str, str]
    skills: tuple[str, ...]
    panels: tuple[str, ...]
    pack_id: str
    pack_version: str
    default_owner_label: str = "desk officer"

    def voice_line(self, key: str) -> str:
        return str(self.voice.get(key, "") or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "short_name": self.short_name,
            "role": self.role,
            "title_line": self.title_line,
            "tagline": self.tagline,
            "temperament": self.temperament,
            "backstory": self.backstory,
            "physical_description": self.physical_description,
            "accent": self.accent,
            "emoji": self.emoji,
            "voice": dict(self.voice),
            "skills": list(self.skills),
            "panels": list(self.panels),
            "pack_id": self.pack_id,
            "pack_version": self.pack_version,
            "default_owner_label": self.default_owner_label,
        }


@dataclass(frozen=True)
class DeskSnapshot:
    """Persona plus live counts — everything the desk page needs for its header."""

    persona: DeskPersona
    pending_sends: int
    pending_questions: int
    status_key: str
    status_line: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona.to_dict(),
            "pending_sends": self.pending_sends,
            "pending_questions": self.pending_questions,
            "status_key": self.status_key,
            "status_line": self.status_line,
        }


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise DeskPackError(msg)


@lru_cache(maxsize=4)
def load_desk(path: str | Path | None = None) -> DeskPersona:
    """Load and validate the desk pack. Cached per path string."""
    p = Path(path) if path is not None else DEFAULT_PACK
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise DeskPackError(f"desk pack unreadable at {p}: {exc}") from exc
    if not isinstance(raw, dict):
        raise DeskPackError(f"{p}: root must be a mapping")

    pack_id = str(raw.get("pack_id") or "").strip()
    pack_version = str(raw.get("pack_version") or "").strip()
    _require(bool(pack_id), f"{p}: pack_id required")
    _require(bool(pack_version), f"{p}: pack_version required")

    persona = raw.get("persona") or {}
    if not isinstance(persona, dict):
        raise DeskPackError(f"{p}: persona must be a mapping")
    bad: list[str] = []
    for k in _REQUIRED_PERSONA:
        if k in ("voice", "skills", "panels"):
            continue
        if not str(persona.get(k) or "").strip():
            bad.append(k)
    if not isinstance(persona.get("voice"), dict):
        bad.append("voice")
    if not isinstance(persona.get("skills"), (list, tuple)):
        bad.append("skills")
    if not isinstance(persona.get("panels"), (list, tuple)):
        bad.append("panels")
    if bad:
        raise DeskPackError(f"{p}: persona missing or empty fields: {bad}")

    voice = {str(k): str(v).strip() for k, v in (persona.get("voice") or {}).items()}
    skills = tuple(str(s).strip() for s in persona["skills"] if str(s).strip())
    panels = tuple(str(x).strip() for x in persona["panels"] if str(x).strip())
    _require(bool(skills), f"{p}: persona.skills must list at least one skill")
    _require(bool(panels), f"{p}: persona.panels must list at least one panel")

    display = raw.get("display") or {}
    if display is None:
        display = {}
    if not isinstance(display, dict):
        raise DeskPackError(f"{p}: display must be a mapping when present")

    return DeskPersona(
        id=str(persona["id"]).strip(),
        name=str(persona["name"]).strip(),
        short_name=str(persona["short_name"]).strip(),
        role=str(persona["role"]).strip(),
        title_line=str(persona["title_line"]).strip(),
        tagline=str(persona["tagline"]).strip(),
        temperament=str(persona["temperament"]).strip(),
        backstory=str(persona["backstory"]).strip(),
        physical_description=str(persona["physical_description"]).strip(),
        accent=str(persona["accent"]).strip(),
        emoji=str(persona["emoji"]).strip() or "📡",
        voice=voice,
        skills=skills,
        panels=panels,
        pack_id=pack_id,
        pack_version=pack_version,
        default_owner_label=str(display.get("default_owner_label") or "desk officer").strip(),
    )


def _status_for(persona: DeskPersona, *, pending_sends: int, pending_questions: int) -> tuple[str, str]:
    """Pick one status key + line. Questions block the human harder than queued sends."""
    if pending_questions > 0:
        key = "pending_questions"
    elif pending_sends > 0:
        key = "pending_sends"
    else:
        key = "idle"
    line = persona.voice_line(key) or key
    return key, line


def desk_snapshot(
    *,
    store: Any = None,
    notes_root: Optional[Path] = None,
    pack_path: str | Path | None = None,
) -> DeskSnapshot:
    """Persona + live queue depths for the desk header.

    Counts are best-effort: a missing store or notes root reports zeros rather than failing
    the whole surface (the persona still loads; empty queues are honest).
    """
    persona = load_desk(str(pack_path) if pack_path is not None else None) if pack_path \
        else load_desk()

    pending_sends = 0
    if notes_root is not None:
        try:
            from omli.notes.send import list_pending
            pending_sends = len(list_pending(notes_root))
        except Exception:
            pending_sends = 0

    pending_questions = 0
    if store is not None:
        try:
            from omli.viz.cockpit import pending_questions as _pq
            pending_questions = len(_pq(store))
        except Exception:
            pending_questions = 0

    key, line = _status_for(persona, pending_sends=pending_sends,
                            pending_questions=pending_questions)
    return DeskSnapshot(
        persona=persona,
        pending_sends=pending_sends,
        pending_questions=pending_questions,
        status_key=key,
        status_line=line,
    )


def clear_desk_cache() -> None:
    """Test seam: drop the pack cache after monkeypatching a fixture file."""
    load_desk.cache_clear()
