"""Append-only outbound outbox shared by comms and note send surfaces.

The state machine is deliberately small:

    compose -> Spec artifact
    queue   -> pending JSONL row + ledger "pending" event
    approve -> transport call + ledger "sent" or "blocked" event

There is no direct send function. The only SMTP path exported here is the approval function,
which reconstructs a scope-gated transport from the queued route and passes the current
per-connection send count into the Connection Registry gate.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from omli.artifacts.provenance import Provenance
from omli.artifacts.schema import Artifact, new_artifact
from omli.artifacts.store import ArtifactStore
from omli.connections.schema import load_registry
from omli.connections.scope_gate import ConnectionAction
from omli.connections.sender import dispatch
from omli.dump.classify import SENSITIVITY_ORDER

Transport = Callable[[dict], dict]

_REPO = Path(__file__).resolve().parents[2]
_BLOCK_FLOOR = "Confidential"
_AGENT = "CommsComposeSurface"
_PACK_NAME = "comms_outbox"
_PACK_VERSION = "0.1.0"
_DRAFT_PAYLOAD_KIND = "outbound_message_draft"


@dataclass(frozen=True)
class OutboxResult:
    ok: bool
    status: str
    ledger_id: str
    target: str
    target_kind: str
    floor: str
    draft_artifact_id: str = ""
    reason: str = ""
    detail: dict = field(default_factory=dict)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today(ts: str) -> str:
    return str(ts or "")[:10]


def outbox_dir(root: Optional[Path] = None) -> Path:
    return (root or _REPO) / "var" / "outbox"


def ledger_path(root: Optional[Path] = None, *, prefix: str = "outbox") -> Path:
    return outbox_dir(root) / f"{prefix}_ledger.jsonl"


def pending_path(root: Optional[Path] = None, *, prefix: str = "outbox") -> Path:
    return outbox_dir(root) / f"{prefix}_pending.jsonl"


def append_row(path: Path, row: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(row), sort_keys=True) + "\n")


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def read_ledger(root: Optional[Path] = None, *, prefix: str = "outbox") -> list[dict]:
    return read_rows(ledger_path(root, prefix=prefix))


def list_pending(root: Optional[Path] = None, *, prefix: str = "outbox") -> list[dict]:
    resolved = {
        row["ledger_id"]
        for row in read_ledger(root, prefix=prefix)
        if row.get("status") in ("sent", "blocked", "rejected")
    }
    return [
        row for row in read_rows(pending_path(root, prefix=prefix))
        if row.get("ledger_id") not in resolved
    ]


def ledger_id(*parts: object) -> str:
    body = "|".join(str(part) for part in parts)
    return "snd-" + hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def _floor_index(sensitivity: str) -> int:
    try:
        return SENSITIVITY_ORDER.index(sensitivity)
    except ValueError:
        return len(SENSITIVITY_ORDER)


def redact_gate(floor: str) -> tuple[bool, str]:
    if _floor_index(floor) >= _floor_index(_BLOCK_FLOOR):
        return False, f"sensitivity {floor} at/above {_BLOCK_FLOOR} floor - blocked"
    return True, floor


#: Per-transport required draft fields. A transport absent here cannot be queued at all —
#: adding one is a deliberate act (a new key + a new approve function), never an accident of
#: a caller passing an unfamiliar string.
_DRAFT_REQUIRED: Mapping[str, tuple[str, ...]] = {
    "smtp": ("connection_id", "to", "subject", "body"),
    # Upwork replies land in an existing room, so there is no recipient and no subject —
    # the thread id IS the address. See omli/comms/upwork.py.
    "upwork": ("connection_id", "thread_id", "body"),
}


def _draft_payload(
    *,
    connection_id: str,
    to: str,
    subject: str,
    body: str,
    from_addr: Optional[str],
    sensitivity: str,
    channel: str,
) -> dict:
    return {
        "kind": _DRAFT_PAYLOAD_KIND,
        "channel": channel,
        "transport": "smtp",
        "connection_id": connection_id,
        "to": to,
        "from_addr": from_addr or "",
        "subject": subject,
        "body": body,
        "sensitivity": sensitivity,
    }


def compose_smtp_draft(
    store: ArtifactStore,
    *,
    connection_id: str,
    to: str,
    subject: str,
    body: str,
    from_addr: Optional[str] = None,
    sensitivity: str = "Internal",
    source_refs: tuple[str, ...] = (),
    channel: str = "email",
) -> Artifact:
    """Write a draft Spec artifact. This function never queues or sends."""
    payload = _draft_payload(
        connection_id=connection_id,
        to=to,
        subject=subject,
        body=body,
        from_addr=from_addr,
        sensitivity=sensitivity,
        channel=channel,
    )
    provenance = Provenance(
        agent=_AGENT,
        pack_name=_PACK_NAME,
        pack_version=_PACK_VERSION,
        source_refs=tuple(source_refs),
        sensitivity=(sensitivity,) if sensitivity else (),
    )
    return store.write(new_artifact("Spec", payload, provenance))


def _assert_draft(draft: Artifact) -> dict:
    payload = dict(draft.payload)
    if draft.kind != "Spec" or payload.get("kind") != _DRAFT_PAYLOAD_KIND:
        raise ValueError("queue_draft requires an outbound message draft Spec artifact")
    transport = str(payload.get("transport") or "")
    required = _DRAFT_REQUIRED.get(transport)
    if required is None:
        raise ValueError(f"unsupported draft transport {payload.get('transport')!r}")
    missing = [name for name in required if not str(payload.get(name) or "")]
    if missing:
        raise ValueError(f"draft missing {', '.join(missing)}")
    return payload


def _payload_for_transport(payload: Mapping[str, object]) -> dict:
    """The dict handed to the transport at approval — the message, not the routing.

    Routing (which connection, which recipient/room) lives on the route so the approver
    rebuilds the transport from it; keeping the two apart is what stops an approval from
    silently re-addressing a queued message.
    """
    if str(payload.get("transport")) == "upwork":
        return {
            "thread_id": str(payload.get("thread_id") or ""),
            "thread_url": str(payload.get("thread_url") or ""),
            "body": str(payload.get("body") or ""),
        }
    out = {
        "subject": str(payload.get("subject") or ""),
        "body": str(payload.get("body") or ""),
    }
    from_addr = str(payload.get("from_addr") or "")
    if from_addr:
        out["from"] = from_addr
    return out


def _route_for(payload: Mapping[str, object]) -> dict:
    transport = str(payload.get("transport") or "")
    route = {
        "kind": transport,
        "connection_id": str(payload["connection_id"]),
        "floor": str(payload.get("sensitivity") or ""),
    }
    if transport == "upwork":
        route["thread_id"] = str(payload["thread_id"])
        route["thread_url"] = str(payload.get("thread_url") or "")
        return route
    route["to"] = str(payload["to"])
    route["from_addr"] = str(payload.get("from_addr") or "")
    return route


def _target_for(payload: Mapping[str, object]) -> tuple[str, str]:
    """(target, target_kind) — the human-readable address this row is about."""
    transport = str(payload.get("transport") or "")
    if transport == "upwork":
        return f"upwork:{payload['connection_id']}:{payload['thread_id']}", "upwork"
    return f"smtp:{payload['connection_id']}:{payload['to']}", "smtp"


def queue_draft(
    draft: Artifact,
    *,
    root: Optional[Path] = None,
    now: Optional[str] = None,
    prefix: str = "outbox",
) -> OutboxResult:
    """Append a pending row for a draft artifact. This function never calls a transport."""
    payload = _assert_draft(draft)
    ts = now or _now()
    floor = str(payload.get("sensitivity") or "Internal")
    target, target_kind = _target_for(payload)
    lid = ledger_id(draft.id, target, ts)
    route = _route_for(payload)

    def _log(status: str, reason: str, detail: dict) -> OutboxResult:
        append_row(ledger_path(root, prefix=prefix), {
            "ledger_id": lid,
            "ts": ts,
            "draft_artifact_id": draft.id,
            "target": target,
            "target_kind": target_kind,
            "floor": floor,
            "status": status,
            "reason": reason,
            "route": route,
        })
        return OutboxResult(
            ok=(status == "sent"),
            status=status,
            ledger_id=lid,
            target=target,
            target_kind=target_kind,
            floor=floor,
            draft_artifact_id=draft.id,
            reason=reason,
            detail=detail,
        )

    allowed, reason = redact_gate(floor)
    if not allowed:
        return _log("blocked", reason, {})

    append_row(pending_path(root, prefix=prefix), {
        "ledger_id": lid,
        "ts": ts,
        "draft_artifact_id": draft.id,
        "target": target,
        "target_kind": target_kind,
        "floor": floor,
        "route": route,
        "payload": _payload_for_transport(payload),
    })
    return _log("pending", "awaiting human approval", {})


def compose_and_queue_smtp(
    store: ArtifactStore,
    *,
    connection_id: str,
    to: str,
    subject: str,
    body: str,
    from_addr: Optional[str] = None,
    sensitivity: str = "Internal",
    source_refs: tuple[str, ...] = (),
    root: Optional[Path] = None,
    now: Optional[str] = None,
    prefix: str = "outbox",
) -> OutboxResult:
    draft = compose_smtp_draft(
        store,
        connection_id=connection_id,
        to=to,
        subject=subject,
        body=body,
        from_addr=from_addr,
        sensitivity=sensitivity,
        source_refs=source_refs,
    )
    return queue_draft(draft, root=root, now=now, prefix=prefix)


def count_sends_today(
    root: Optional[Path] = None,
    *,
    connection_id: str,
    day: Optional[str] = None,
    prefix: str = "outbox",
) -> int:
    target_day = day or _today(_now())
    total = 0
    for row in read_ledger(root, prefix=prefix):
        route = row.get("route") or {}
        if not isinstance(route, dict):
            route = {}
        row_connection = route.get("connection_id")
        if row_connection is None and str(row.get("target") or "").startswith("smtp:"):
            bits = str(row["target"]).split(":", 2)
            row_connection = bits[1] if len(bits) > 1 else ""
        if (
            row.get("status") == "sent"
            and row_connection == connection_id
            and _today(str(row.get("ts") or "")) == target_day
        ):
            total += 1
    return total


def _smtp_transport(
    connection_id: str,
    to: str,
    *,
    from_addr: Optional[str] = None,
    sensitivity_tags: tuple[str, ...] = (),
    sends_today: Optional[int] = None,
    registry_path: Optional[Path] = None,
    senders=None,
    resolve=None,
) -> Transport:
    reg_path = registry_path or _REPO / "packs" / "connection_registry.example.yaml"

    def _send(payload: dict) -> dict:
        connection = load_registry(reg_path).get(connection_id)
        action = ConnectionAction(
            connection_id,
            "send-email",
            path=to,
            sensitivity_tags=tuple(sensitivity_tags),
            sends_today=sends_today,
        )
        enriched = dict(payload)
        if from_addr and "from" not in enriched:
            enriched["from"] = from_addr
        kwargs = {}
        if senders is not None:
            kwargs["senders"] = senders
        if resolve is not None:
            kwargs["resolve"] = resolve
        out = dispatch(connection, action, enriched, **kwargs)
        return {
            "ok": out.ok,
            "decision": out.decision,
            "reason": out.reason,
            **out.detail,
        }

    return _send


def _pending_row(ledger_id_value: str, root: Optional[Path], prefix: str) -> dict:
    row = next(
        (item for item in read_rows(pending_path(root, prefix=prefix))
         if item.get("ledger_id") == ledger_id_value),
        None,
    )
    if row is None:
        raise LookupError(f"no pending send {ledger_id_value!r}")
    if ledger_id_value not in {item.get("ledger_id") for item in list_pending(root, prefix=prefix)}:
        raise LookupError(f"pending send {ledger_id_value!r} is already resolved")
    return row


def approve_pending_smtp(
    ledger_id_value: str,
    *,
    root: Optional[Path] = None,
    registry_path: Optional[Path] = None,
    senders=None,
    resolve=None,
    by: str = "",
    prefix: str = "outbox",
    now: Optional[str] = None,
) -> OutboxResult:
    """Human approval act for one queued SMTP draft. This is the only SMTP send path here."""
    row = _pending_row(ledger_id_value, root, prefix)
    route = row.get("route") or {}
    if not isinstance(route, dict) or route.get("kind") != "smtp":
        raise ValueError(f"pending row {ledger_id_value!r} is not an smtp route")
    ts = now or _now()
    sends_today = count_sends_today(
        root,
        connection_id=str(route["connection_id"]),
        day=_today(ts),
        prefix=prefix,
    )
    transport = _smtp_transport(
        str(route["connection_id"]),
        str(route["to"]),
        from_addr=str(route.get("from_addr") or "") or None,
        sensitivity_tags=(str(route.get("floor") or ""),) if route.get("floor") else (),
        sends_today=sends_today,
        registry_path=registry_path,
        senders=senders,
        resolve=resolve,
    )
    detail = transport(dict(row.get("payload") or {}))
    status = "sent" if detail.get("ok") else "blocked"
    approval_reason = f"human-approved{f' by {by}' if by else ''}"
    reason = approval_reason if status == "sent" else f"{approval_reason}; transport failed: {detail}"
    append_row(ledger_path(root, prefix=prefix), {
        "ledger_id": ledger_id_value,
        "ts": ts,
        "draft_artifact_id": row.get("draft_artifact_id", ""),
        "target": row["target"],
        "target_kind": row["target_kind"],
        "floor": row["floor"],
        "status": status,
        "reason": reason,
        "by": by,
        "route": route,
    })
    return OutboxResult(
        ok=(status == "sent"),
        status=status,
        ledger_id=ledger_id_value,
        target=str(row["target"]),
        target_kind=str(row["target_kind"]),
        floor=str(row["floor"]),
        draft_artifact_id=str(row.get("draft_artifact_id") or ""),
        reason=reason,
        detail=detail,
    )


def reject_pending(
    ledger_id_value: str,
    *,
    reason: str = "",
    root: Optional[Path] = None,
    by: str = "",
    prefix: str = "outbox",
    now: Optional[str] = None,
) -> OutboxResult:
    row = _pending_row(ledger_id_value, root, prefix)
    ts = now or _now()
    detail_reason = f"human-rejected{f' by {by}' if by else ''}{f': {reason}' if reason else ''}"
    append_row(ledger_path(root, prefix=prefix), {
        "ledger_id": ledger_id_value,
        "ts": ts,
        "draft_artifact_id": row.get("draft_artifact_id", ""),
        "target": row["target"],
        "target_kind": row["target_kind"],
        "floor": row["floor"],
        "status": "rejected",
        "reason": detail_reason,
        "by": by,
        "route": row.get("route") or {},
    })
    return OutboxResult(
        ok=False,
        status="rejected",
        ledger_id=ledger_id_value,
        target=str(row["target"]),
        target_kind=str(row["target_kind"]),
        floor=str(row["floor"]),
        draft_artifact_id=str(row.get("draft_artifact_id") or ""),
        reason=detail_reason,
    )
