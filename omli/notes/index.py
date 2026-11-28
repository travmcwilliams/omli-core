"""Semantic index for notes — vectors in their own var/notes.sqlite via VectorStore.

Notes get a DEDICATED sqlite DB (not logdb.sqlite, which is a delete-and-rebuild
derived projection) so the note vectors are durable and independent. We reuse the
shared VectorStore (it takes any connection); the only note-specific addition is
delete-by-record — notes are edited and removed, so stale chunks must be evicted
(the shared logdb usage is append-only by convention, but this is our own DB).

Reindex is idempotent by content hash: on every save we evict the note's prior rows
and re-add current chunks, so identical content re-embeds to identical rows.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from omli.logdb.vector_store import VectorHit, VectorStore
from omli.notes.embed import Embedder, default_embedder
from omli.notes.models import Note

_REPO = Path(__file__).resolve().parents[2]
_CHUNK_CHARS = 500


def index_db_path(root: Optional[Path] = None) -> Path:
    return (root or _REPO) / "var" / "notes.sqlite"


def _connect(root: Optional[Path] = None) -> sqlite3.Connection:
    path = index_db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(str(path))


def _chunks(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= _CHUNK_CHARS:
        return [text]
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for para in text.split("\n"):
        if size + len(para) > _CHUNK_CHARS and buf:
            out.append("\n".join(buf))
            buf, size = [], 0
        buf.append(para)
        size += len(para) + 1
    if buf:
        out.append("\n".join(buf))
    return out


def _content_id(note_id: str, chunk: str, embedder: str) -> str:
    return hashlib.sha256(f"{note_id}\x00{embedder}\x00{chunk}".encode("utf-8")).hexdigest()


class NoteIndex:
    """Semantic note index: one embedder, cosine top-k, evict-and-readd reindex."""

    def __init__(self, root: Optional[Path] = None,
                 embedder: Optional[Embedder] = None, embedder_name: str = "") -> None:
        self.root = root
        self.conn = _connect(root)
        self.store = VectorStore(self.conn)
        if embedder is None:
            embedder, embedder_name = default_embedder()
        self.embed = embedder
        self.embedder_name = embedder_name

    def close(self) -> None:
        self.conn.close()

    def remove_note(self, note_id: str) -> int:
        cur = self.conn.execute("DELETE FROM vectors WHERE record_id = ?", (note_id,))
        self.conn.commit()
        return cur.rowcount

    def index_note(self, note: Note) -> int:
        """Evict the note's prior rows, then add current chunks. Returns chunks written."""
        self.remove_note(note.id)
        now = datetime.now(timezone.utc).isoformat()
        written = 0
        for i, chunk in enumerate(_chunks(note.searchable_text())):
            if not chunk.strip():
                continue                       # a run of blank lines: nothing to embed
            cid = _content_id(note.id, chunk, self.embedder_name)
            ok = self.store.add(
                content_id=cid, record_id=note.id, source=f"note:{note.id}",
                project=note.project, kind="note", ts=note.updated or now,
                chunk_index=i, preview=chunk[:280], embedder=self.embedder_name,
                vector=self.embed(chunk), created_at=now)
            written += 1 if ok else 0
        self.conn.commit()
        return written

    def search(self, query: str, k: int = 8,
               project: Optional[str] = None) -> list[VectorHit]:
        if not (query or "").strip():
            return []                          # blank query: no hits, embedder not called
        return self.store.search(self.embed(query), self.embedder_name, k=k,
                                 project=project)

    def count(self) -> int:
        return self.store.count(self.embedder_name)


# --------------------------------------------------------------------------- #
# Reindex-on-write wiring
# --------------------------------------------------------------------------- #
# The lexical corpus reads the note FILES fresh on every retrieve (files are the
# source of truth), so only the semantic index needs a write hook. wire() registers
# one store hook bound to a root's NoteIndex; idempotent per root.
_WIRED: dict[str, NoteIndex] = {}


def wire(root: Optional[Path] = None) -> NoteIndex:
    """Register a reindex hook so every save/delete updates the semantic index."""
    key = str(index_db_path(root))
    if key in _WIRED:
        return _WIRED[key]
    idx = NoteIndex(root=root)
    from omli.notes import store as _store
    _store.register_indexer(lambda n: idx.index_note(n), lambda nid: idx.remove_note(nid))
    _WIRED[key] = idx
    return idx


def sweep_reindex(root: Optional[Path] = None) -> dict:
    """Reindex every on-disk note. Idempotent by content hash (N3)."""
    from omli.notes.store import list_notes
    idx = NoteIndex(root=root)
    n = 0
    try:
        for note in list_notes(root):
            idx.index_note(note)
            n += 1
    finally:
        idx.close()
    return {"reindexed": n}


def reindex(note: Note, root: Optional[Path] = None) -> int:
    """Open the note index, (re)index one note, close. Explicit call for entrypoints that
    don't use the store's global hook (server routes, CLI) — hermetic and per-root."""
    idx = NoteIndex(root=root)
    try:
        return idx.index_note(note)
    finally:
        idx.close()


def deindex(note_id: str, root: Optional[Path] = None) -> int:
    idx = NoteIndex(root=root)
    try:
        return idx.remove_note(note_id)
    finally:
        idx.close()


def unwire_all() -> None:
    """Drop all wired indexes and their store hooks (tests use this for isolation)."""
    from omli.notes import store as _store
    _store.clear_indexers()
    for idx in _WIRED.values():
        idx.close()
    _WIRED.clear()
