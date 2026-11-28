"""Notification levels — how loud a project is, as data, on one axis only.

Every registered project announces; each chooses a LEVEL. That was the sign-off
(``docs/design/terminal-slack-roundtrip.proposed.md`` §"2. Noise", 2026-07-26), and it
replaced the boolean opt-in the record originally contemplated. This module is the whole
consumer side of it: resolve a project's level, and answer one question —

    does this project's level admit this class of event?

**The level governs VERBOSITY, never urgency.** It cannot make anything happen sooner or
hold a terminal longer. How long the hub waits for an answer is a different axis entirely,
keyed on what the session is blocked on (``wait_reason``) and owned by
:mod:`omli.comms.policy` over ``packs/comms_roundtrip.yaml``. Nothing here imports that
module, mentions a duration, or has any path to one — the separation is structural, and
there is a test asserting a project's level does not move the wait by a second.

**Primitive 1.** Core owns the EVENT CLASSES (below) and the resolution rules; the pack
(``packs/notify_levels.yaml``) owns every level name and every admission. No level name
appears anywhere in ``omli/``.

**Two absences that are deliberately NOT silence.** A project with no ``notify`` field, and
a project with no registry entry at all, both resolve to the pack's ``default_level``. The
sign-off is "all projects announce"; the registry is where a project turns itself DOWN, not
an allowlist it must appear on to be heard. What does fail closed is an *unrecognized* level
name — a typo in a pack must never be able to start announcing, so it lands on
``fail_closed_level``, which the loader requires to admit nothing.

**``skip`` is a different axis too.** ``skip: true`` means "not an ingestion source" — the
hub itself is skipped and is precisely the project that announces today. Enumeration here
walks every entry, never just the active ones.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional, Sequence

import yaml

from omli.context.composer import registry_path
from omli.ingest.registry import load_project_registry

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_LADDER = _REPO / "packs" / "notify_levels.yaml"

#: The classes of event a level may admit. STRUCTURAL, like :data:`omli.milestones.KINDS`:
#: each one is a distinct code path that decides to speak, so a pack may choose which levels
#: admit it but cannot invent one. Named for what the event does to the reader, not for what
#: produced it — that is what lets one ladder govern comms and milestones alike.
#:
#: * ``blocking``  — a question nothing proceeds without until a human answers it.
#: * ``milestone`` — a fact worth knowing that asks for nothing (a sprint finished).
#: * ``routine``   — a session-finished summary that needs no answer at all.
EVENT_CLASSES: tuple[str, ...] = ("blocking", "milestone", "routine")


class NotifyLadderError(ValueError):
    """The ladder pack is malformed. Raised loudly — a guessed level is a guessed volume."""


@dataclass(frozen=True)
class NotifyLevel:
    """One rung: a name, what it admits, and what it is for."""

    name: str
    admits: frozenset[str]
    description: str = ""

    def allows(self, event_class: str) -> bool:
        return str(event_class) in self.admits


@dataclass(frozen=True)
class NotifyLadder:
    ladder_id: str
    ladder_version: str
    levels: Mapping[str, NotifyLevel]
    default_level: str
    fail_closed_level: str

    @property
    def default(self) -> NotifyLevel:
        return self.levels[self.default_level]

    @property
    def fail_closed(self) -> NotifyLevel:
        return self.levels[self.fail_closed_level]

    def resolve(self, level: Optional[str]) -> NotifyLevel:
        """The level a name selects. Unset -> the default; unrecognized -> fail closed.

        The asymmetry is the point and it is chosen here, once: not choosing is ordinary and
        gets the useful default, while a name nobody defined is a mistake and gets silence.
        """
        name = str(level or "").strip()
        if not name:
            return self.default
        found = self.levels.get(name)
        return found if found is not None else self.fail_closed

    def admits(self, level: Optional[str], event_class: str) -> bool:
        """Does `level` admit `event_class`? An unknown class is never admitted."""
        if str(event_class) not in EVENT_CLASSES:
            return False
        return self.resolve(level).allows(event_class)


# --------------------------------------------------------------------------- #
# Loading the ladder
# --------------------------------------------------------------------------- #
def parse_ladder(data: Mapping) -> NotifyLadder:
    """Validate a ladder mapping. Loud on anything ambiguous."""
    if not isinstance(data, Mapping):
        raise NotifyLadderError("notify ladder must be a mapping")

    raw = data.get("levels")
    if not isinstance(raw, Mapping) or not raw:
        raise NotifyLadderError("notify ladder: 'levels' must be a non-empty mapping")

    levels: dict[str, NotifyLevel] = {}
    for name, body in raw.items():
        if not isinstance(body, Mapping):
            raise NotifyLadderError(f"notify ladder: levels.{name} must be a mapping")
        admits = body.get("admits")
        if admits is None:
            admits = []
        if not isinstance(admits, (list, tuple)):
            raise NotifyLadderError(
                f"notify ladder: levels.{name}.admits must be a list (use [] for silence)")
        unknown = [str(c) for c in admits if str(c) not in EVENT_CLASSES]
        if unknown:
            raise NotifyLadderError(
                f"notify ladder: levels.{name}.admits names unknown event class(es) "
                f"{unknown}; known: {list(EVENT_CLASSES)}")
        levels[str(name)] = NotifyLevel(
            name=str(name),
            admits=frozenset(str(c) for c in admits),
            description=str(body.get("description") or ""),
        )

    default_level = str(data.get("default_level") or "")
    if default_level not in levels:
        raise NotifyLadderError(
            f"notify ladder: default_level {default_level!r} is not one of {sorted(levels)}")

    fail_closed_level = str(data.get("fail_closed_level") or "")
    if fail_closed_level not in levels:
        raise NotifyLadderError(
            f"notify ladder: fail_closed_level {fail_closed_level!r} is not one of "
            f"{sorted(levels)}")
    # A fail-closed level that announces something is not fail-closed, and the mistake would
    # be invisible: every typo'd level in every pack would quietly start speaking. Refuse the
    # ladder instead.
    if levels[fail_closed_level].admits:
        raise NotifyLadderError(
            f"notify ladder: fail_closed_level {fail_closed_level!r} admits "
            f"{sorted(levels[fail_closed_level].admits)} — a fail-closed level must admit "
            f"nothing, or an unrecognized level would announce")

    return NotifyLadder(
        ladder_id=str(data.get("ladder_id") or ""),
        ladder_version=str(data.get("ladder_version") or ""),
        levels=levels,
        default_level=default_level,
        fail_closed_level=fail_closed_level,
    )


def load_ladder(path: Optional[Path] = None) -> NotifyLadder:
    """Load and validate the notify ladder. Cached per resolved path."""
    return _load_cached(Path(path or DEFAULT_LADDER).resolve())


@lru_cache(maxsize=8)
def _load_cached(path: Path) -> NotifyLadder:
    return parse_ladder(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


# --------------------------------------------------------------------------- #
# Per-project resolution (the registry supplies the choice; the ladder its meaning)
# --------------------------------------------------------------------------- #
def _entries(path: Optional[Path]) -> tuple:
    """Every registry entry, including ``skip: true`` ones — skip is about ingestion.

    Where the registry lives is :func:`omli.context.composer.registry_path`'s answer, not a
    second opinion of our own — that function is hub-env aware and one file names projects.

    A missing or malformed registry yields nothing rather than raising: a lookup falls back
    to the ladder's default (see :func:`level_for`) and an enumeration returns empty. Neither
    invents a project, and neither takes a broken file as licence to announce more.
    """
    p = Path(path) if path else registry_path()
    if not p.exists():
        return ()
    try:
        return load_project_registry(p).entries
    except (ValueError, OSError):
        return ()


def level_for(project: str, *, hub: Optional[Path] = None,
              path: Optional[Path] = None, ladder: Optional[NotifyLadder] = None) -> str:
    """The resolved level NAME governing `project`.

    A project with no entry, or an entry with no ``notify`` field, gets the ladder's default —
    absence of a choice is not an opt-out (see the module docstring). A level the ladder does
    not define gets ``fail_closed_level``.
    """
    ladder = ladder or load_ladder()
    wanted = str(project or "")
    for entry in _entries(path or (registry_path(hub) if hub else None)):
        if entry.name == wanted:
            return ladder.resolve(entry.notify).name
    return ladder.default.name


def admits(project: str, event_class: str, *, hub: Optional[Path] = None,
           path: Optional[Path] = None, ladder: Optional[NotifyLadder] = None) -> bool:
    """May `project` announce an event of `event_class`? The one question callers ask."""
    ladder = ladder or load_ladder()
    return ladder.admits(level_for(project, hub=hub, path=path, ladder=ladder), event_class)


def announcing_projects(event_class: str, *, hub: Optional[Path] = None,
                        path: Optional[Path] = None,
                        ladder: Optional[NotifyLadder] = None,
                        candidates: Optional[Sequence[str]] = None) -> tuple[str, ...]:
    """Registered projects whose level admits `event_class`, in registry order.

    `candidates` narrows the sweep to specific ids (the CLI's ``--project``) without changing
    the rule that decides. Enumeration walks the registry because that is the list of
    projects; a lookup (:func:`admits`) does not need one and so does not require it.
    """
    ladder = ladder or load_ladder()
    wanted = None if candidates is None else {str(c) for c in candidates}
    out = []
    for entry in _entries(path or registry_path(hub)):
        if wanted is not None and entry.name not in wanted:
            continue
        if ladder.admits(entry.notify, event_class):
            out.append(entry.name)
    return tuple(out)


__all__ = [
    "EVENT_CLASSES",
    "NotifyLadder",
    "NotifyLadderError",
    "NotifyLevel",
    "admits",
    "announcing_projects",
    "level_for",
    "load_ladder",
    "parse_ladder",
]
