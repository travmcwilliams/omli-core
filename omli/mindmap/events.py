"""EditStore — append-only mind-map edit events, folded to a per-node summary.

Same footing as ``omli.sprints.store`` and ``omli.identity.store``: every edit is
one JSONL line in ``var/mindmap_events.jsonl`` (never rewritten), and the current
attribution ("who last touched node N, how many times, how much") is a fold of
those lines. This log — not the last-writer-wins map snapshot — is the durable
source of truth for attribution, so concurrent saves never lose history.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

EDIT_LOG = "var/mindmap_events.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EditStore:
    def __init__(self, path: str | Path = EDIT_LOG) -> None:
        self._path = Path(path)

    def append(self, map_id: str, ops: list[dict[str, Any]], *,
               at: Optional[str] = None) -> list[dict[str, Any]]:
        """Append edit ops for ``map_id``, stamping map id + timestamp. Returns the records."""
        if not ops:
            return []
        at = at or _utc_now_iso()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        recs = [{"map_id": map_id, "ts": at, **op} for op in ops]
        with self._path.open("a", encoding="utf-8") as fh:
            for rec in recs:
                fh.write(json.dumps(rec) + "\n")
        return recs

    def for_map(self, map_id: str) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("map_id") == map_id:
                out.append(rec)
        return out

    def summary_for_map(self, map_id: str) -> dict[str, Any]:
        """Fold edits into per-node attribution + per-editor totals for the map."""
        nodes: dict[str, dict[str, Any]] = {}
        editors: dict[str, int] = {}
        for rec in self.for_map(map_id):
            name = rec.get("actor_name", "")
            if name:
                editors[name] = editors.get(name, 0) + 1
            nid = rec.get("node_id")
            if not nid:
                continue
            s = nodes.setdefault(nid, {"last_editor": "", "last_edited_at": "",
                                       "edit_count": 0, "magnitude": 0.0, "editors": []})
            if name:
                s["last_editor"] = name
                if name not in s["editors"]:
                    s["editors"].append(name)
            s["last_edited_at"] = rec.get("ts", "") or s["last_edited_at"]
            s["edit_count"] += 1
            s["magnitude"] += float(rec.get("magnitude", 0) or 0)
        return {"nodes": nodes, "editors": editors}
