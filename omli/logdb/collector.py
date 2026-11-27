"""Collector — a background thread that keeps the log database current, continuously.

"All logs are collected" must hold while OMLi runs, not just after someone remembers to
run ``python -m omli.logdb ingest``. The collector runs a full pass on a fixed cadence
(default 60s):

1. **ingest** var/ logs (size+mtime skip makes an idle pass nearly free);
2. **ingest transcripts** — Claude session logs under ~/.claude/projects (pack-toggled);
3. **interpret + embed** the new records through the EmbedPipeline into the SQLite
   vector store, so the vector db is never more than one interval behind the logs.

Same failure discipline as the runtime logger: a pass that throws logs nothing and tries
again next tick — it can never take the server down. The embed stage is batch-bounded, so
a large backlog drains across passes without ever blowing the cadence.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

from omli.logdb.compact import compact_heartbeats
from omli.logdb.config import load_config, load_retention
from omli.logdb.db import LogDB
from omli.logdb.ingest import ingest
from omli.logdb.pipeline import EmbedPipeline


class Collector:
    """Periodic ingest + interpret + embed of the hub's logs."""

    def __init__(self, var_dir: str | Path, db_path: str | Path,
                 interval_s: float = 60.0, embed: bool = True) -> None:
        self.var_dir = Path(var_dir)
        self.db_path = Path(db_path)
        self.interval_s = interval_s
        self.passes = 0
        self.records_added = 0
        self.last_error: Optional[str] = None
        self.config = load_config(self.var_dir.parent)
        self.retention = load_retention(self.var_dir.parent)
        self.beats_compacted = 0
        self.pipeline: Optional[EmbedPipeline] = (
            EmbedPipeline(self.var_dir.parent, self.db_path, config=self.config)
            if embed else None)
        self.chunks_embedded = 0
        self.embed_error: Optional[str] = None
        self.backlog = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def collect_once(self) -> int:
        """One full pass (ingest -> transcripts -> embed); returns records added.
        Never raises."""
        added = 0
        pass_error: Optional[str] = None
        try:
            with LogDB(self.db_path) as db:
                report = ingest(self.var_dir, db)
                added += report.total_new
                if self.retention.runtime_raw_days > 0:
                    # Idle-cheap after the first roll: the SELECT finds nothing until
                    # a new day crosses the retention boundary. VACUUM is deliberately
                    # NOT run here — space reclaim is an explicit CLI act.
                    comp = compact_heartbeats(
                        db, raw_days=self.retention.runtime_raw_days)
                    self.beats_compacted += comp.beats_deleted
                if self.config.transcripts:
                    try:
                        from omli.logdb.transcripts import (default_transcripts_root,
                                                            ingest_transcripts)
                        root = default_transcripts_root()
                        if root.exists():
                            trep = ingest_transcripts(root, db)
                            added += trep.total_new
                    except Exception as exc:   # transcripts are optional input
                        pass_error = f"transcripts: {type(exc).__name__}: {exc}"
            self.passes += 1
            self.records_added += added
            self.last_error = pass_error
        except Exception as exc:   # collection must never crash the host process
            self.last_error = f"{type(exc).__name__}: {exc}"
            return 0

        if self.pipeline is not None:
            prep = self.pipeline.run_once()
            self.chunks_embedded += prep.chunks_embedded
            self.embed_error = prep.error
            try:
                with LogDB(self.db_path) as db:
                    from omli.logdb.vector_store import VectorStore
                    self.backlog = self.pipeline.backlog(db, VectorStore(db.conn))
            except Exception:
                pass
        return added

    def start(self) -> "Collector":
        if self._thread is not None:
            return self

        def _loop() -> None:
            # The boot catch-up runs HERE, not in start(): start() is called from the viz
            # server's startup hook, which cannot bind the port until it returns. A pass
            # over a large log takes far longer than a bind should wait.
            self.collect_once()
            while not self._stop.wait(self.interval_s):
                self.collect_once()

        self._thread = threading.Thread(target=_loop, name="omli-log-collector",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


_COLLECTOR: Optional[Collector] = None


def start_collector(var_dir: str | Path, db_path: str | Path,
                    interval_s: float = 60.0) -> Collector:
    """Start (or return) the process-wide collector."""
    global _COLLECTOR
    if _COLLECTOR is None:
        _COLLECTOR = Collector(var_dir, db_path, interval_s=interval_s).start()
    return _COLLECTOR


def get_collector() -> Optional[Collector]:
    return _COLLECTOR
