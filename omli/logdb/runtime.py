"""Runtime logger — a durable heartbeat every second OMLi is running, plus access rows.

The hub's logs were event-driven only: if nothing happened, nothing was written, so "was
OMLi even up at 14:03?" was unanswerable (the viz server's out/err logs sit at 0 bytes).
This closes that gap with a background thread that appends one heartbeat row per second —
pid, uptime, thread count, request/error counters — and a hook the server's middleware
calls to log every HTTP request as its own row.

Rows go to ``var/runtime/YYYY-MM-DD.jsonl`` (one file per day, append-only, ~86k rows/day
at 1 Hz). The logdb ingester picks these up like any other source; heartbeats carry no
``detail`` text so they are database-queryable but never bloat the embedding corpus, while
request/lifecycle rows do carry text and become searchable.

Failure discipline: logging must never take the server down. Every write is wrapped; a
full disk degrades to silence, not a crash.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RuntimeLogger:
    """Appends heartbeat / request / lifecycle rows to a daily JSONL file."""

    def __init__(self, run_dir: str | Path, interval_s: float = 1.0) -> None:
        self.run_dir = Path(run_dir)
        self.interval_s = interval_s
        self.started_at = _utcnow()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.requests_total = 0
        self.errors_total = 0
        self._requests_at_last_beat = 0

    # -- writing ---------------------------------------------------------------
    def _write(self, row: dict) -> None:
        """Append one row; never raises (logging must not take the server down)."""
        try:
            now = row.get("ts") or _utcnow().isoformat()
            path = self.run_dir / f"{now[:10]}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def log_event(self, event: str, detail: str = "", **fields) -> None:
        self._write({"ts": _utcnow().isoformat(), "event": event,
                     "pid": os.getpid(), "detail": detail, **fields})

    def log_request(self, method: str, path: str, status: int, ms: float) -> None:
        self.requests_total += 1
        if status >= 500:
            self.errors_total += 1
        self._write({
            "ts": _utcnow().isoformat(), "event": "request", "pid": os.getpid(),
            "method": method, "path": path, "status": status, "ms": round(ms, 1),
            "detail": f"{method} {path} {status} {round(ms, 1)}ms",
        })

    def _heartbeat(self) -> None:
        now = _utcnow()
        delta = self.requests_total - self._requests_at_last_beat
        self._requests_at_last_beat = self.requests_total
        self._write({
            "ts": now.isoformat(), "event": "heartbeat", "pid": os.getpid(),
            "uptime_s": int((now - self.started_at).total_seconds()),
            "threads": threading.active_count(),
            "requests_total": self.requests_total,
            "requests_1s": delta,
            "errors_total": self.errors_total,
        })

    # -- lifecycle ---------------------------------------------------------------
    def start(self) -> "RuntimeLogger":
        if self._thread is not None:
            return self
        self.log_event("start", detail=f"runtime logger started, pid {os.getpid()}, "
                                       f"interval {self.interval_s}s")

        def _loop() -> None:
            while not self._stop.wait(self.interval_s):
                self._heartbeat()

        self._thread = threading.Thread(target=_loop, name="omli-runtime-log", daemon=True)
        self._thread.start()
        atexit.register(self.stop)
        return self

    def stop(self) -> None:
        if self._thread is None or self._stop.is_set():
            return
        self._stop.set()
        self.log_event("stop", detail=f"runtime logger stopped after "
                       f"{int((_utcnow() - self.started_at).total_seconds())}s, "
                       f"{self.requests_total} requests")


_LOGGER: Optional[RuntimeLogger] = None


def start_runtime_logger(run_dir: str | Path, interval_s: float = 1.0) -> RuntimeLogger:
    """Start (or return) the process-wide runtime logger."""
    global _LOGGER
    if _LOGGER is None:
        _LOGGER = RuntimeLogger(run_dir, interval_s=interval_s).start()
    return _LOGGER


def get_runtime_logger() -> Optional[RuntimeLogger]:
    return _LOGGER
