"""Atomicity lint — nudge notes toward one idea each (Evergreen principle).

Research (docs/design/notes-tool-methodology-and-evidence.md) found atomicity is
validated on both sides: cognitively (composable, reusable units) and for retrieval
(AtomicRAG — context-complete, single-topic units retrieve more accurately than
coarse chunks). This is a *lint*, not a hard gate: it returns advisory warnings the
capture surface can surface, never blocks a save.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:                              # avoid an import cycle at runtime
    from omli.notes.models import Note

_HEADING = re.compile(r"^#{1,6}\s+\S", re.M)
_BODY_MAX_CHARS = 1500                          # beyond this, likely more than one idea
_MULTI_TOPIC_TITLE = re.compile(r"\b(and|&|,|;|\+)\b", re.I)


def lint_atomic(note: "Note") -> list[str]:
    """Return advisory warnings when a note looks like it holds more than one idea.

    A MOC (Map of Content) is a deliberate hub of many links, so it is exempt from the
    heading/length checks — its job is aggregation, not a single atom.
    """
    warnings: list[str] = []
    if note.kind == "moc":
        return warnings

    headings = _HEADING.findall(note.body or "")
    if len(headings) >= 2:
        warnings.append(
            f"{len(headings)} headings — an atomic note is usually one section; "
            "consider splitting into separate notes.")

    if len(note.body or "") > _BODY_MAX_CHARS:
        warnings.append(
            f"body is {len(note.body)} chars (>{_BODY_MAX_CHARS}) — long notes tend to "
            "cover multiple ideas; consider splitting.")

    if _MULTI_TOPIC_TITLE.search(note.title or ""):
        warnings.append(
            "title joins multiple topics (and/&/,/;/+) — an atomic note names one concept.")

    return warnings


def is_atomic(note: "Note") -> bool:
    """True when the note raises no atomicity warnings."""
    return not lint_atomic(note)
