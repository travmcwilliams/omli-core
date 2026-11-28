"""OMLi note tool — atomic, RAG-watched notes over the mind-map graph.

A capture/authoring surface (blg-55ad336ffd25) that sits beside the gated artifact
chain like omli.mindmap: notes are atomic Evergreen-style units, persisted as
Markdown+frontmatter under var/notes/, indexed into both the lexical mind-map corpus
and the semantic vector store, represented on the mind-map graph as note nodes with
typed-edge backlinks, and sent (redacted, gated) to connected projects or comms.

See docs/design/notes-tool-feature-research.md and
docs/design/notes-tool-methodology-and-evidence.md.
"""

from omli.notes.models import NOTE_KINDS, Note, NoteLink
from omli.notes.store import (
    backlinks,
    delete_note,
    list_notes,
    load_note,
    make_note,
    new_id,
    save_note,
    update_note,
)
from omli.notes.atomic import is_atomic, lint_atomic
from omli.notes.entity import stamp_for_note

__all__ = [
    "Note", "NoteLink", "NOTE_KINDS",
    "make_note", "save_note", "load_note", "update_note", "delete_note",
    "list_notes", "backlinks", "new_id",
    "lint_atomic", "is_atomic", "stamp_for_note",
]
