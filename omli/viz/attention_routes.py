"""Routes for the attention indicator — everything waiting on a human, one number.

The HUD's Decisions button already glows for pending DecisionRecords (U-3); this
aggregates the OTHER human queues the Close-the-Loops program created, so nothing
waits invisibly (P5's human gates only work if the human can see them):

- pending lessons (``MemoryStore.pending()`` — the /lessons review queue)
- staging drafts awaiting production promotion (``packs/staging/*.yaml``)
- proposed governance findings (``var/governance_findings.jsonl``)
- open issues (``IssueStore.open()``)

Everything is read fresh per request from the durable files — no cache, no second
state store. APIRouter on the lessons/program precedent; auth middleware applies.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter

from omli.agents.reflector import MemoryStore
from omli.issues import IssueStore

_REPO = Path(__file__).resolve().parents[2]

# Test seams — tests monkeypatch these to tmp paths.
LESSONS_PATH = _REPO / "var" / "lessons.jsonl"
ISSUES_PATH = _REPO / "var" / "issues.jsonl"
FINDINGS_PATH = _REPO / "var" / "governance_findings.jsonl"
STAGING_DIR = _REPO / "packs" / "staging"

router = APIRouter()


def _proposed_findings(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            if json.loads(line).get("status") == "proposed":
                n += 1
        except json.JSONDecodeError:
            continue
    return n


def attention_summary() -> dict:
    items = [
        {"key": "lessons", "label": "lessons to review",
         "count": len(MemoryStore(LESSONS_PATH).pending()) if LESSONS_PATH.exists() else 0,
         "href": "/lessons"},
        {"key": "staging", "label": "staging drafts awaiting promotion",
         "count": len(list(STAGING_DIR.glob("*.yaml"))) if STAGING_DIR.exists() else 0,
         "href": "/program"},
        {"key": "findings", "label": "proposed findings",
         "count": _proposed_findings(FINDINGS_PATH), "href": "/program"},
        {"key": "issues", "label": "open issues",
         "count": len(IssueStore(ISSUES_PATH).open()) if ISSUES_PATH.exists() else 0,
         "href": "/program"},
    ]
    return {"items": items, "total": sum(i["count"] for i in items)}


@router.get("/api/attention")
def api_attention():
    return attention_summary()
