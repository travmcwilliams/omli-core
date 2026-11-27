"""Persist notes as Markdown + YAML frontmatter under var/notes/ (one file per id).

Mirrors omli.mindmap.store: a plain, human-readable, editor-openable file per note
(the local-first / plain-text storage decision from the requirements discussion) with
safe-id validation. Notes are Obsidian-readable but OMLi owns the format.

The store also owns the *reindex hook*: every write can notify a registered indexer so
the RAG surfaces (lexical corpus + semantic vector store) stay in sync with the files.
The hook is injected (default: none) so Sprint-1 storage has zero index dependency and
tests stay hermetic; Sprint 2 registers the real dual indexer.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import yaml

from omli.notes.entity import stamp_for_note
from omli.notes.models import Note, NoteLink

_REPO = Path(__file__).resolve().parents[2]
_NOTES_DIR = _REPO / "var" / "notes"
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")
_FM_SPLIT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)

# Reindex hooks: called after every save/delete. Return value ignored (indexers may
# return a chunk count), so the type is Callable[..., object], not -> None.
_ON_SAVE: list[Callable[[Note], object]] = []
_ON_DELETE: list[Callable[[str], object]] = []


def notes_dir(root: Optional[Path] = None) -> Path:
    return (root or _REPO) / "var" / "notes"


def register_indexer(on_save: Callable[[Note], object],
                     on_delete: Optional[Callable[[str], object]] = None) -> None:
    """Register a reindex hook. Idempotent-ish: a caller registers once at wiring time."""
    if on_save not in _ON_SAVE:
        _ON_SAVE.append(on_save)
    if on_delete and on_delete not in _ON_DELETE:
        _ON_DELETE.append(on_delete)


def clear_indexers() -> None:
    """Drop all hooks (tests use this to stay hermetic)."""
    _ON_SAVE.clear()
    _ON_DELETE.clear()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(raw: str) -> str:
    s = _SLUG_STRIP.sub("-", str(raw or "").strip().lower()).strip("-")
    return s[:48] or "note"


def _short_hash(text: str) -> str:
    import hashlib
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def new_id(title: str, *, salt: str = "") -> str:
    """A safe, human-legible id: <title-slug>-<hash>. Deterministic given title+salt."""
    return f"{slugify(title)}-{_short_hash(title + '|' + (salt or _now()))}"


def _note_path(note_id: str, root: Optional[Path] = None) -> Path:
    if not _SAFE_ID.match(note_id):
        raise ValueError(f"invalid note id: {note_id!r}")
    return notes_dir(root) / f"{note_id}.md"


# --------------------------------------------------------------------------- #
# Markdown <-> Note
# --------------------------------------------------------------------------- #
def to_markdown(note: Note) -> str:
    fm = yaml.safe_dump(note.frontmatter(), sort_keys=False, allow_unicode=True)
    return f"---\n{fm}---\n\n{note.body or ''}".rstrip() + "\n"


def from_markdown(text: str) -> Note:
    m = _FM_SPLIT.match(text or "")
    if not m:
        raise ValueError("note file has no YAML frontmatter block")
    data = yaml.safe_load(m.group(1)) or {}
    if not isinstance(data, dict):
        raise ValueError("note frontmatter is not a mapping")
    data["body"] = (m.group(2) or "").strip()
    return Note.from_dict(data)


# --------------------------------------------------------------------------- #
# CRUD
# --------------------------------------------------------------------------- #
def make_note(title: str, *, body: str = "", distill: str = "", cue: str = "",
              project: str = "", kind: str = "note", note_id: str = "",
              links: Iterable[NoteLink] = (), tags: Iterable[str] = (),
              owner: str = "unassigned", sensitivity: str = "",
              now: Optional[str] = None) -> Note:
    """Build a fully-stamped Note (not yet persisted). id is derived when absent."""
    ts = now or _now()
    nid = note_id or new_id(title, salt=ts)
    if not _SAFE_ID.match(nid):
        raise ValueError(f"invalid note id: {nid!r}")
    stamp = stamp_for_note(note_id=nid, title=title, distill=distill, body=body,
                           owner=owner, sensitivity=sensitivity, project=project)
    return Note(id=nid, title=title, body=body, distill=distill, cue=cue,
                created=ts, updated=ts, project=project, kind=kind,
                links=tuple(links), tags=tuple(tags), entity=stamp)


def save_note(note: Note, root: Optional[Path] = None) -> str:
    """Write the note to var/notes/<id>.md and fire reindex hooks. Returns the id."""
    path = _note_path(note.id, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(to_markdown(note), encoding="utf-8")
    for hook in list(_ON_SAVE):
        hook(note)
    return note.id


def load_note(note_id: str, root: Optional[Path] = None) -> Note:
    path = _note_path(note_id, root)
    if not path.exists():
        raise FileNotFoundError(note_id)
    return from_markdown(path.read_text(encoding="utf-8"))


def update_note(note_id: str, root: Optional[Path] = None, *, now: Optional[str] = None,
                **changes: Any) -> Note:
    """Load, apply field changes, bump `updated`, persist, reindex. Returns the new Note."""
    from dataclasses import replace
    current = load_note(note_id, root)
    changes.setdefault("updated", now or _now())
    updated = replace(current, **changes)
    save_note(updated, root)
    return updated


def delete_note(note_id: str, root: Optional[Path] = None) -> bool:
    path = _note_path(note_id, root)
    existed = path.exists()
    if existed:
        path.unlink()
    for hook in list(_ON_DELETE):
        hook(note_id)
    return existed


def list_notes(root: Optional[Path] = None) -> list[Note]:
    d = notes_dir(root)
    if not d.exists():
        return []
    out: list[Note] = []
    for p in sorted(d.glob("*.md")):
        try:
            out.append(from_markdown(p.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            continue
    return out


def daily_note_id(day: str) -> str:
    return f"daily-{day}"


def daily_note(root: Optional[Path] = None, *, day: Optional[str] = None,
               now: Optional[str] = None) -> Note:
    """Return today's daily-capture note, creating it if absent (a fast landing surface).

    `day` is an ISO date (YYYY-MM-DD); defaults to today's UTC date. Idempotent: a
    second call the same day loads the existing note rather than overwriting it.
    """
    ts = now or _now()
    day = day or ts[:10]
    nid = daily_note_id(day)
    path = _note_path(nid, root)
    if path.exists():
        return load_note(nid, root)
    note = make_note(f"Daily — {day}", kind="daily", note_id=nid, now=ts,
                     distill="", body="")
    save_note(note, root)
    return note


def backlinks(note_id: str, root: Optional[Path] = None) -> list[tuple[str, NoteLink]]:
    """Every (source_note_id, link) that points AT note_id — the backlinks pane."""
    out: list[tuple[str, NoteLink]] = []
    for n in list_notes(root):
        for lnk in n.links:
            if lnk.target == note_id:
                out.append((n.id, lnk))
    return out
