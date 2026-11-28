"""Memory-recall reader — per-task timelines from RECORDED recall events.

Reads the durable event sink's daily files (``var/events/YYYY-MM-DD.jsonl``) and groups
the ``retrieved`` events — emitted at the retrieval seam in ``omli/agents/base.py``:
what was queried, what came back, with what score, for which task/artifact — into a
per-task timeline for the /recall page. ``model_call`` rows for the same artifact are
kept as timeline markers so a recall can be seen in the context of the attempt it fed.

Strictly read-only over appended facts (Primitive 4): this module never writes, and it
never invents data — an empty window yields an empty timeline, not demo events.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional


def load_recall_events(events_dir: str | Path, *, days: int = 7,
                       today: Optional[str] = None) -> dict:
    """Group the last ``days`` of recorded recall events into per-task timelines.

    Returns ``{"days": n, "total": recall_count, "tasks": [...]}`` where each task is
    ``{"artifact", "first_ts", "last_ts", "recalls": [...], "model_calls": [...]}``,
    most recently active task first. Missing dir / unparsable lines degrade to empty —
    the viz shows what was recorded, nothing more.
    """
    directory = Path(events_dir)
    days = max(1, int(days))
    anchor = date.fromisoformat(today) if today else date.today()
    cutoff = anchor - timedelta(days=days - 1)

    tasks: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.jsonl")) if directory.is_dir() else []:
        try:
            file_day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if file_day < cutoff or file_day > anchor:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            event = row.get("event")
            artifact = str(row.get("artifact") or "")
            if not artifact or event not in ("retrieved", "model_call"):
                continue
            task = tasks.setdefault(artifact, {"artifact": artifact,
                                               "recalls": [], "model_calls": []})
            ts = str(row.get("ts") or "")
            if event == "retrieved":
                task["recalls"].append({
                    "ts": ts,
                    "seq": row.get("seq"),
                    "k": row.get("k"),
                    "refs": row.get("refs") or [],
                    "scores": row.get("scores") or [],
                    "kinds": row.get("kinds") or [],
                    "query": str(row.get("query") or ""),
                })
            else:
                task["model_calls"].append({
                    "ts": ts,
                    "model": row.get("model"),
                    "pack": row.get("pack"),
                })

    out = []
    total = 0
    for task in tasks.values():
        if not task["recalls"]:
            continue  # tasks that never recalled anything are not recall timelines
        task["recalls"].sort(key=lambda r: (r["ts"], r.get("seq") or 0))
        task["model_calls"].sort(key=lambda m: m["ts"])
        task["first_ts"] = task["recalls"][0]["ts"]
        task["last_ts"] = task["recalls"][-1]["ts"]
        total += len(task["recalls"])
        out.append(task)
    out.sort(key=lambda t: t["last_ts"], reverse=True)
    return {"days": days, "total": total, "tasks": out}
