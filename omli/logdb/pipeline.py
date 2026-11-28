"""Pipeline — interpret and embed new log records as they arrive, incrementally.

The batch CLI path (prep -> corpus file -> embed -> JSONL index) rebuilds the world each
run; this is the *as-we-go* path the collector calls every pass. It keeps a durable cursor
``(ingested_at, record_id)`` in the database and, each pass:

1. reads the next batch of records past the cursor (skipping excluded sources — runtime
   heartbeat/access rows stay SQL-queryable metrics, not embeddings);
2. **interprets** each record exactly like prep does — clean, min-chars filter, chunk with
   overlap, project+kind header woven into the text;
3. **embeds** each chunk through the configured embedder (named in packs/logdb.yaml) and
   inserts into the VectorStore, dedup'd globally by content hash.

Failure discipline: an embedding error (Ollama down, model missing) ends the pass early
and the cursor does NOT advance past the failed record — the next pass retries exactly
there, and already-stored chunks skip via ``has()``. A pass can never crash the host.

Two records sharing one ``ingested_at`` stamp (batch ingests do) are ordered by record_id,
so the composite cursor never skips a same-stamp sibling.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from omli.logdb.config import PipelineConfig, load_config
from omli.logdb.db import LogDB
from omli.logdb.prep import chunk_text, clean_text
from omli.logdb.vector_store import VectorStore

_CURSOR_KEY = "embed_cursor"


@dataclass
class PipelineReport:
    records_seen: int = 0
    records_skipped: int = 0     # excluded source / too short
    chunks_embedded: int = 0
    chunks_deduped: int = 0
    chunks_failed: int = 0       # embedder rejected the chunk itself -> quarantined
    exhausted: bool = True       # False = more backlog remains after this pass
    error: Optional[str] = None  # FATAL only: backend down, pass stopped early


def _load_cursor(store: VectorStore) -> tuple:
    raw = store.get_state(_CURSOR_KEY, "")
    if not raw:
        return ("", "")
    try:
        d = json.loads(raw)
        return (str(d.get("ingested_at", "")), str(d.get("record_id", "")))
    except ValueError:
        return ("", "")


def _save_cursor(store: VectorStore, ingested_at: str, record_id: str) -> None:
    store.set_state(_CURSOR_KEY, json.dumps(
        {"ingested_at": ingested_at, "record_id": record_id}))


_QUARANTINE_KEY = "embed_quarantine"


def _quarantine(store: VectorStore, content_id: str, record_id: str, reason: str) -> None:
    """Remember a chunk the embedder rejected (capped list, newest last) so it is
    inspectable/retryable later instead of silently lost."""
    try:
        items = json.loads(store.get_state(_QUARANTINE_KEY, "[]"))
    except ValueError:
        items = []
    items.append({"content_id": content_id, "record_id": record_id, "reason": reason})
    store.set_state(_QUARANTINE_KEY, json.dumps(items[-200:]))


def _embed_chunk(emb, body: str):
    """(vector, None) on success; (None, 'chunk') for an input-specific rejection
    (HTTP status from the backend — retried once first); raises for connection-level
    failures, which mean the backend is down and the pass must stop."""
    import urllib.error
    for attempt in (0, 1):
        try:
            return emb.embed_one(body), None
        except urllib.error.HTTPError:
            if attempt == 1:
                return None, "chunk"
    return None, "chunk"    # pragma: no cover - loop always returns


class EmbedPipeline:
    """Incremental interpret+embed over one log database."""

    def __init__(self, hub: Path, db_path: Path,
                 config: Optional[PipelineConfig] = None, embedder: Any = None) -> None:
        self.hub = Path(hub)
        self.db_path = Path(db_path)
        self.config = config or load_config(self.hub)
        self._embedder = embedder     # injectable for tests; else built from config

    def embedder(self):
        if self._embedder is None:
            from omli.vectors.embedder import make_embedder
            self._embedder = make_embedder(
                self.config.embedder, model=self.config.model, host=self.config.host)
        return self._embedder

    def _excluded(self, source: str) -> bool:
        return any(source.startswith(p) for p in self.config.exclude_sources)

    def backlog(self, db: LogDB, store: VectorStore) -> int:
        """Records not yet interpreted (cheap COUNT past the cursor)."""
        ing, rid = _load_cursor(store)
        return db.query(
            "SELECT COUNT(*) AS n FROM records "
            "WHERE (ingested_at > ? OR (ingested_at = ? AND record_id > ?))",
            (ing, ing, rid))[0]["n"]

    def run_once(self, batch: Optional[int] = None) -> PipelineReport:
        """One bounded pass. Returns counts; never raises."""
        report = PipelineReport()
        batch = batch or self.config.batch_records
        try:
            with LogDB(self.db_path) as db:
                store = VectorStore(db.conn)
                emb = self.embedder()
                name = self.config.embedder_name
                now = datetime.now(timezone.utc).isoformat()
                ing, rid = _load_cursor(store)
                rows = db.query(
                    "SELECT record_id, source, ts, project, kind, text, n_chars, "
                    "       ingested_at FROM records "
                    "WHERE (ingested_at > ? OR (ingested_at = ? AND record_id > ?)) "
                    "ORDER BY ingested_at, record_id LIMIT ?",
                    (ing, ing, rid, batch))
                report.exhausted = len(rows) < batch
                last_good: Optional[tuple] = None   # cursor written ONCE per pass

                for row in rows:
                    if self._excluded(row["source"]) or not row["text"]:
                        report.records_skipped += 1
                        last_good = (row["ingested_at"], row["record_id"])
                        report.records_seen += 1
                        continue
                    text = clean_text(row["text"])
                    if len(text) < self.config.min_chars:
                        report.records_skipped += 1
                        last_good = (row["ingested_at"], row["record_id"])
                        report.records_seen += 1
                        continue
                    header = " ".join(x for x in (row["project"], row["kind"]) if x)
                    ok = True
                    for i, chunk in enumerate(chunk_text(
                            text, self.config.max_chars, self.config.overlap)):
                        body = (header + ": " + chunk) if header else chunk
                        content_id = hashlib.sha256(body.encode("utf-8")).hexdigest()
                        if store.has(content_id):
                            report.chunks_deduped += 1
                            continue
                        try:
                            vector, failure = _embed_chunk(emb, body)
                        except Exception as exc:   # backend down: stop, retry next pass
                            report.error = f"{type(exc).__name__}: {exc}"
                            ok = False
                            break
                        if failure:                # this chunk is rejected: quarantine,
                            report.chunks_failed += 1   # keep the drain moving
                            _quarantine(store, content_id, row["record_id"],
                                        f"embedder rejected chunk (len {len(body)})")
                            continue
                        store.add(
                            content_id=content_id, record_id=row["record_id"],
                            source=row["source"], project=row["project"] or "",
                            kind=row["kind"] or "", ts=row["ts"], chunk_index=i,
                            preview=body[:200], embedder=name, vector=vector,
                            created_at=now)
                        report.chunks_embedded += 1
                        if report.chunks_embedded % 50 == 0:
                            store.commit()   # short transactions: readers never starve
                    if not ok:
                        report.exhausted = False
                        break              # cursor stays before this record -> retried
                    last_good = (row["ingested_at"], row["record_id"])
                    report.records_seen += 1
                if last_good is not None:
                    _save_cursor(store, *last_good)
                store.commit()
        except Exception as exc:            # the pipeline can never crash the host
            report.error = f"{type(exc).__name__}: {exc}"
            report.exhausted = False
        return report

    def search(self, query: str, k: int = 8, project: Optional[str] = None,
               source_like: Optional[str] = None):
        """Semantic search over the vector db with the SAME embedder that built it."""
        if not (query or "").strip():
            return []                          # blank query: no hits, embedder not called
        with LogDB(self.db_path) as db:
            store = VectorStore(db.conn)
            qv = self.embedder().embed_one(query)
            return store.search(qv, self.config.embedder_name, k=k,
                                project=project, source_like=source_like)
