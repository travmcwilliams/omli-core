"""Activity beacon — let any project announce what it's doing to the OMLi Mind.

A beacon is an append-only fact (Primitive 4): "<project> did <action> (<status>)". It is
POSTed to the viz server for live display; if that's unreachable, it's appended locally so
nothing is lost. No orchestration — projects stay autonomous and only *announce*.

    from omli.beacon import beat
    beat("my-project", action="backtest", status="start", detail="…")
    ...work...
    beat("my-project", action="backtest", status="done", detail="…")

status convention: "start" (light up) · "progress" · "done" (relax, green) · "error" (red).
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_OMLI_ROOT = Path(__file__).resolve().parents[1]
ACTIVITY_LOG = _OMLI_ROOT / "var" / "activity.jsonl"
# Honors $OMLI_PORT (default 8077) so beacons reach a non-default Mind instance.
VIZ_URL = f"http://127.0.0.1:{os.environ.get('OMLI_PORT', '8077')}/api/activity"


def beat(
    project: str,
    action: str,
    status: str = "run",
    detail: str = "",
    *,
    url: str = VIZ_URL,
    timeout: float = 0.5,
    **extra: Any,
) -> dict:
    """Announce one unit of activity. Fire-and-forget: never raises into the caller."""
    rec = {
        "project": project, "action": action, "status": status, "detail": detail,
        "ts": datetime.now(timezone.utc).isoformat(), **extra,
    }
    # SENTLI S2: stamp identity fields without breaking fire-and-forget.
    if not rec.get("agent_identity"):
        rec["agent_identity"] = extra.get("agent_identity") or "omli.beacon"
    if not rec.get("active_goal_id"):
        try:
            from omli.sentli.goal import current_goal_id
            rec["active_goal_id"] = extra.get("active_goal_id") or current_goal_id() or "goal-unscoped"
        except Exception:
            rec["active_goal_id"] = extra.get("active_goal_id") or "goal-unscoped"
    body = json.dumps(rec).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        urllib.request.urlopen(req, timeout=timeout).read()
    except Exception:
        _append_local(rec)  # server down — keep the fact locally
    return rec


def _append_local(rec: dict) -> None:
    try:
        ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ACTIVITY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass
