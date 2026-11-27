"""Outbound comms *chains* — multi-recipient packages with Slack lifecycle notify.

A chain ties together several pending/sent ledger rows (e.g. the same review
slate emailed to two external reviewers) and posts to Slack when:

  * each recipient send reaches status=sent (or blocked)
  * every recipient in the chain has sent (all parties "delivered" from our side)
  * a later trail event is recorded against the chain (manual or watcher)

"Received" is honest: Graph sendMail 202 means *we handed the message to Exchange*
and asked to save it in Sent — it is **not** a Gmail open/delivery receipt. When a
reply lands in a monitored mailbox later, call :func:`record_event` with kind=reply.

Chains live under ``var/comms/chains/`` as append-friendly JSON (gitignored var/).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_REPO = Path(__file__).resolve().parents[2]
CHAINS_DIR = _REPO / "var" / "comms" / "chains"
DEFAULT_SLACK_CONNECTION = "notes_slack"
DEFAULT_SLACK_CHANNEL = "#all-omli"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _chain_path(chain_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in chain_id)[:80]
    return CHAINS_DIR / f"{safe}.json"


def save_chain(chain: dict[str, Any]) -> Path:
    CHAINS_DIR.mkdir(parents=True, exist_ok=True)
    path = _chain_path(str(chain["chain_id"]))
    path.write_text(json.dumps(chain, indent=2, sort_keys=True), encoding="utf-8")
    return path


def load_chain(chain_id: str) -> Optional[dict[str, Any]]:
    path = _chain_path(chain_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_chains() -> list[dict[str, Any]]:
    if not CHAINS_DIR.exists():
        return []
    out = []
    for p in sorted(CHAINS_DIR.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def create_chain(
    *,
    chain_id: str,
    title: str,
    recipients: list[str],
    note_id: str = "",
    ledger_ids: Optional[list[str]] = None,
    attachment: str = "",
    slack_connection: str = DEFAULT_SLACK_CONNECTION,
    slack_channel: str = DEFAULT_SLACK_CHANNEL,
    notify_owner: str = "",
    meta: Optional[dict] = None,
) -> dict[str, Any]:
    """Register a new multi-recipient outbound chain (before or after queueing sends)."""
    chain = {
        "chain_id": chain_id,
        "title": title,
        "created_at": _now(),
        "recipients": list(recipients),
        "note_id": note_id,
        "ledger_ids": list(ledger_ids or []),
        "attachment": attachment,
        "slack_connection": slack_connection,
        "slack_channel": slack_channel,
        "notify_owner": notify_owner,
        "status_by_recipient": {r: "pending" for r in recipients},
        "events": [{"ts": _now(), "kind": "created", "detail": "chain registered"}],
        "meta": dict(meta or {}),
    }
    save_chain(chain)
    return chain


def attach_ledger(chain_id: str, ledger_id: str, recipient: str) -> None:
    chain = load_chain(chain_id)
    if not chain:
        return
    lids = list(chain.get("ledger_ids") or [])
    if ledger_id not in lids:
        lids.append(ledger_id)
    chain["ledger_ids"] = lids
    mapping = dict(chain.get("ledger_to_recipient") or {})
    mapping[ledger_id] = recipient
    chain["ledger_to_recipient"] = mapping
    save_chain(chain)


def _slack_post(text: str, *, connection_id: str, channel: str) -> dict:
    """Post a status line to Slack via the governed connection (auto-approved status only).

    Status posts are Internal floor and use the same scope gate as any other post.
    Failures return ok=False and never raise — notify must not break approve.
    """
    try:
        from omli.connections.schema import load_registry
        from omli.connections.scope_gate import ConnectionAction
        from omli.connections.sender import dispatch
        from omli.notes.send import _default_registry_path

        reg_path = Path(os.environ.get("OMLI_CONNECTION_REGISTRY") or _default_registry_path())
        connection = load_registry(reg_path).get(connection_id)
        action = ConnectionAction(connection_id, "post", path=channel,
                                  sensitivity_tags=("Internal",))
        out = dispatch(connection, action, {"text": text})
        return {"ok": out.ok, "decision": out.decision, "reason": out.reason, **out.detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def record_event(chain_id: str, kind: str, detail: str = "", *,
                 recipient: str = "", notify: bool = True) -> None:
    chain = load_chain(chain_id)
    if not chain:
        return
    events = list(chain.get("events") or [])
    events.append({"ts": _now(), "kind": kind, "detail": detail, "recipient": recipient})
    chain["events"] = events
    if recipient and kind in ("sent", "blocked", "rejected", "reply", "received"):
        st = dict(chain.get("status_by_recipient") or {})
        st[recipient] = kind
        chain["status_by_recipient"] = st
    save_chain(chain)
    if notify:
        title = chain.get("title") or chain_id
        ch = chain.get("slack_channel") or DEFAULT_SLACK_CHANNEL
        conn = chain.get("slack_connection") or DEFAULT_SLACK_CONNECTION
        who = f" · {recipient}" if recipient else ""
        text = f"*Comms chain* `{chain_id}` — {title}\n`{kind}`{who}"
        if detail:
            text += f"\n{detail}"
        # All-parties check
        statuses = chain.get("status_by_recipient") or {}
        if statuses and all(s == "sent" for s in statuses.values()):
            text += "\n:white_check_mark: *All recipients: sent* (Graph accepted; not a Gmail open receipt)."
        _slack_post(text, connection_id=conn, channel=ch)


def on_send_result(result: Any, *, route: dict, root: Optional[Path] = None) -> None:
    """Hook from approve_pending — notify chain if route carries chain_id."""
    chain_id = (route or {}).get("chain_id")
    if not chain_id:
        return
    recipient = (route or {}).get("to") or ""
    kind = "sent" if getattr(result, "ok", False) else "blocked"
    detail = getattr(result, "reason", "") or ""
    if getattr(result, "detail", None):
        d = result.detail
        if isinstance(d, dict) and d.get("error"):
            detail = str(d.get("error"))
        elif isinstance(d, dict) and d.get("attachments") is not None:
            detail = f"attachments={d.get('attachments')}"
    attach_ledger(chain_id, getattr(result, "ledger_id", ""), recipient)
    record_event(chain_id, kind, detail, recipient=recipient, notify=True)


def summarize_chain(chain_id: str) -> str:
    chain = load_chain(chain_id)
    if not chain:
        return f"unknown chain {chain_id}"
    lines = [f"{chain.get('title')} ({chain_id})",
             f"recipients: {', '.join(chain.get('recipients') or [])}"]
    for r, s in (chain.get("status_by_recipient") or {}).items():
        lines.append(f"  {r}: {s}")
    return "\n".join(lines)
