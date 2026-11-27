"""Persist cross-project conversations under var/conversations/ (one JSON per id).

The fast read path for the history panel (list / load). Mirrors omli.cot.store —
same safe-id guard, same newest-first list summaries — so the converse tool gains a
reviewable history the same way the chain-of-thought tool has a "Recent:" list.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omli.converse.models import ConversationRecord

_REPO = Path(__file__).resolve().parents[2]
_CONVERSATIONS_DIR = _REPO / "var" / "conversations"
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def make_conversation_id(project_a: str, project_b: str, created_at: str) -> str:
    """A safe, sortable id derived from the timestamp + the two project names."""
    stamp = re.sub(r"[^0-9]", "", created_at)[:14] or "00000000000000"
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", f"{project_a}-{project_b}").strip("-").lower()
    return f"{stamp}-{slug}"[:64]


def _conversation_path(conv_id: str) -> Path:
    if not _SAFE_ID.match(conv_id):
        raise ValueError(f"invalid conversation id: {conv_id!r}")
    return _CONVERSATIONS_DIR / f"{conv_id}.json"


def save_conversation(record: ConversationRecord) -> str:
    """Write the conversation JSON; returns the id."""
    if not record.id:
        raise ValueError("conversation id required")
    path = _conversation_path(record.id)
    _CONVERSATIONS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_dict(), indent=2), encoding="utf-8")
    return record.id


def load_conversation(conv_id: str) -> ConversationRecord:
    path = _conversation_path(conv_id)
    if not path.exists():
        raise FileNotFoundError(conv_id)
    return ConversationRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))


def list_conversations() -> list[dict[str, Any]]:
    if not _CONVERSATIONS_DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(_CONVERSATIONS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            out.append({
                "id": data.get("id", path.stem),
                "project_a": data.get("project_a", ""),
                "project_b": data.get("project_b", ""),
                "goal": data.get("goal", ""),
                "rounds": data.get("rounds", 0),
                "message_count": len(data.get("messages", [])),
                "stopped_reason": data.get("stopped_reason", ""),
                "created_at": data.get("created_at", ""),
            })
        except Exception:
            continue
    # newest first by created_at (ISO sorts lexically), falling back to filename order
    out.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return out
