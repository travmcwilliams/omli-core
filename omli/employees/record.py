"""Service records — one append-only JSONL file per employee (Primitive 4).

`var/personnel/<employee_id>.jsonl` holds the employee's employment history as events:
assignments taken, outcomes recorded. Nothing is ever rewritten; a correction is a new
event. This is the per-person view; the per-run view stays in `var/engine_runs.jsonl`
(which stamps employee_id), so auditors can pivot either way.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from omli.context.composer import hub_root

PERSONNEL_DIR = "var/personnel"


class ServiceRecord:
    """Append-only event log for one employee."""

    def __init__(self, employee_id: str, hub: Optional[Path] = None) -> None:
        self.employee_id = employee_id
        self._path = (hub or hub_root()) / PERSONNEL_DIR / f"{employee_id}.jsonl"

    @property
    def path(self) -> Path:
        return self._path

    def append(self, event: str, **fields: Any) -> dict:
        """Write one event line; returns the record written."""
        rec = {"at": datetime.now(timezone.utc).isoformat(),
               "employee": self.employee_id, "event": event, **fields}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def history(self) -> list[dict]:
        """All events, oldest first. Malformed lines are skipped, never repaired."""
        if not self._path.exists():
            return []
        out: list[dict] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
