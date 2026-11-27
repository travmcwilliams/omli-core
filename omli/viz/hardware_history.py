"""In-memory time-series buffer for the floor HUD's system-monitor panel.

``omli.viz.hardware`` emits *instantaneous* samples; the monitor panel also wants a
short rolling history to draw live + recent graphs. This module keeps a bounded ring
buffer of recent samples, flattened to the scalar fields a line chart can plot, so the
graph survives a browser reload without needing any persisted log or background daemon.

  * ``FIELDS``            — the plottable channels (key, label, unit, group). This is the
                            single source of truth for both the flatten step and the
                            panel's *selectable pills* (one pill per field).
  * ``record(sample)``    — flatten one ``read_hardware()`` sample and append it.
  * ``sample_and_record`` — take a fresh live sample, record it, and return it (so one
                            endpoint call can both serve "live" and grow the history).
  * ``history(limit)``    — recent flattened samples, oldest→newest, for the charts.
  * ``series(field)``     — one channel as ``[(t, value)]`` pairs.

No daemon (Primitive: no orchestrator/always-on process): the buffer only grows when the
HUD polls, exactly like the non-blocking CPU counters in ``hardware``. History is
best-effort and process-local — it resets on server restart, which is fine for a live HUD.
A single lock guards the deque so the async server and any poller never race.
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

from omli.viz.hardware import read_hardware

# ~15 minutes of history at the HUD's ~1s poll cadence. Bounded so memory can't grow.
MAX_SAMPLES = 900

# The plottable channels. `path` is the key path into a read_hardware() sample; a missing
# path (e.g. GPU absent) yields None and is simply skipped for that sample. Order here is
# the order the selectable pills render in.
FIELDS: tuple[dict[str, Any], ...] = (
    {"key": "cpu",        "path": ("cpu", "percent"),   "label": "CPU",        "unit": "%",    "group": "compute", "max": 100},
    {"key": "mem",        "path": ("mem", "percent"),   "label": "Memory",     "unit": "%",    "group": "compute", "max": 100},
    {"key": "gpu",        "path": ("gpu", "percent"),   "label": "GPU",        "unit": "%",    "group": "compute", "max": 100},
    {"key": "gpu_temp",   "path": ("gpu", "temp_c"),    "label": "GPU temp",   "unit": "°C", "group": "compute", "max": None},
    {"key": "cpu_freq",   "path": ("cpu", "freq_mhz"),  "label": "CPU clock",  "unit": "MHz",  "group": "compute", "max": None},
    {"key": "net_down",   "path": ("net", "down_mbps"), "label": "Net ↓", "unit": "Mbps", "group": "io",      "max": None},
    {"key": "net_up",     "path": ("net", "up_mbps"),   "label": "Net ↑", "unit": "Mbps", "group": "io",      "max": None},
    {"key": "disk_read",  "path": ("disk", "read_mbs"), "label": "Disk read",  "unit": "MB/s", "group": "io",      "max": None},
    {"key": "disk_write", "path": ("disk", "write_mbs"),"label": "Disk write", "unit": "MB/s", "group": "io",      "max": None},
    {"key": "procs",      "path": ("procs",),           "label": "Processes",  "unit": "",     "group": "system",  "max": None},
)

_LOCK = threading.RLock()
_BUFFER: deque[dict[str, Any]] = deque(maxlen=MAX_SAMPLES)


def _dig(sample: dict[str, Any], path: tuple[str, ...]) -> Optional[float]:
    """Follow `path` into a nested sample; None if any hop is missing/not a number."""
    cur: Any = sample
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur if isinstance(cur, (int, float)) else None


def flatten(sample: dict[str, Any]) -> dict[str, Optional[float]]:
    """Reduce a nested ``read_hardware()`` sample to the flat scalar channels in FIELDS."""
    return {f["key"]: _dig(sample, f["path"]) for f in FIELDS}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def record(sample: dict[str, Any], *, at: Optional[str] = None) -> dict[str, Any]:
    """Flatten one live sample and append it to the ring buffer (with a timestamp).

    `at` is injectable for deterministic tests; production passes None → wall-clock now.
    Returns the flattened, timestamped row that was stored.
    """
    row = {"t": at or _now_iso(), **flatten(sample)}
    with _LOCK:
        _BUFFER.append(row)
    return row


def sample_and_record() -> dict[str, Any]:
    """Take a fresh live hardware sample, record it into history, and return it.

    Lets a single endpoint serve the live reading and grow the history in one call.
    """
    sample = read_hardware()
    record(sample)
    return sample


def history(limit: Optional[int] = None) -> list[dict[str, Any]]:
    """Recent flattened samples, oldest→newest. `limit` keeps only the newest N."""
    with _LOCK:
        rows = list(_BUFFER)
    if limit is not None and limit >= 0:
        rows = rows[-limit:]
    return rows


def series(field: str, limit: Optional[int] = None) -> list[tuple[str, Optional[float]]]:
    """One channel as (timestamp, value) pairs — the shape a line chart consumes."""
    if field not in {f["key"] for f in FIELDS}:
        raise KeyError(f"unknown hardware field {field!r}")
    return [(r["t"], r.get(field)) for r in history(limit)]


def fields() -> list[dict[str, Any]]:
    """The plottable channels' metadata — one entry per selectable monitor pill."""
    return [dict(f) for f in FIELDS]  # shallow copies so callers can't mutate FIELDS


def clear() -> None:
    """Drop all buffered history (test hook / manual reset)."""
    with _LOCK:
        _BUFFER.clear()


def size() -> int:
    with _LOCK:
        return len(_BUFFER)
