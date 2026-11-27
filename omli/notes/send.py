"""Outbound send-to router — redact, gate, transport, ledger (v1 is outbound-only).

Every outbound note passes three checks in order, fail-closed:

  1. REDACT  — the entity stamp's Sensitivity floor. At/above Confidential the send is
               BLOCKED (never leaves the hub) — the same floor omli.dump.redact enforces
               for previews. Public/Internal pass.
  2. APPROVE — consequential sends (anything external, or above Internal) enter a pending
               queue until a human approves; internal project sends at/below Internal
               auto-approve.
  3. TRANSPORT — project (context-sync drop), webhook (POST body+frontmatter), or email
               (Gmail draft, always human-confirmed).

Every attempt — blocked, pending, or sent — appends an immutable ledger row naming the
note, target, and floor. Transports are injectable so tests never touch the network or a
real project; production wires the real ones.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from omli.connections.schema import load_registry
from omli.connections.scope_gate import ConnectionAction
from omli.connections.sender import dispatch
from omli.dump.classify import SENSITIVITY_ORDER
from omli.notes.entity import sensitivity_of
from omli.notes.models import Note
from omli.notes.store import notes_dir

_REPO = Path(__file__).resolve().parents[2]
_BLOCK_FLOOR = "Confidential"           # at/above this, an outbound send is blocked
_AUTO_FLOOR = "Internal"                # at/below this AND an internal target -> auto-approve
_AUTO_TARGETS = frozenset({"project"})  # internal, low-risk transports

Transport = Callable[[dict], dict]      # payload -> {ok, detail}


def _default_registry_path() -> Path:
    """The Connection Registry the comms transports read.

    Order: ``OMLI_CONNECTION_REGISTRY`` env → live ``var/connection_registry.yaml``
    (gitignored machine registry) → example pack shipped in-repo.
    """
    override = os.environ.get("OMLI_CONNECTION_REGISTRY")
    if override:
        return Path(override)
    live = _REPO / "var" / "connection_registry.yaml"
    if live.is_file():
        return live
    return _REPO / "packs" / "connection_registry.example.yaml"


def _floor_index(sensitivity: str) -> int:
    try:
        return SENSITIVITY_ORDER.index(sensitivity)
    except ValueError:
        return len(SENSITIVITY_ORDER)   # unknown -> treat as most sensitive (fail closed)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Ledger + pending queue (append-only jsonl under var/notes/)
# --------------------------------------------------------------------------- #
def _ledger_path(root: Optional[Path]) -> Path:
    return notes_dir(root).parent / "notes_outbox_ledger.jsonl"


def _pending_path(root: Optional[Path]) -> Path:
    return notes_dir(root).parent / "notes_outbox_pending.jsonl"


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def read_ledger(root: Optional[Path] = None) -> list[dict]:
    return _read(_ledger_path(root))


def list_pending(root: Optional[Path] = None) -> list[dict]:
    """Pending sends not yet resolved (approved/blocked)."""
    resolved = {r["ledger_id"] for r in read_ledger(root)
                if r.get("status") in ("sent", "blocked", "rejected")}
    return [p for p in _read(_pending_path(root)) if p["ledger_id"] not in resolved]


def _ledger_id(note_id: str, target: str, ts: str) -> str:
    import hashlib
    return "snd-" + hashlib.sha1(f"{note_id}|{target}|{ts}".encode()).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# Payload
# --------------------------------------------------------------------------- #
def note_payload(note: Note) -> dict:
    """What ships: body + frontmatter (title, distill, links, entity stamp travel along)."""
    return {"id": note.id, "title": note.title, "body": note.body,
            "distill": note.distill, "frontmatter": note.frontmatter()}


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #
def redact_gate(note: Note) -> tuple[bool, str]:
    """(allowed, reason). Fail-closed at/above the Confidential floor."""
    floor = sensitivity_of(note.entity)
    if _floor_index(floor) >= _floor_index(_BLOCK_FLOOR):
        return False, f"sensitivity {floor} at/above {_BLOCK_FLOOR} floor — blocked"
    return True, floor


def requires_approval(note: Note, target_kind: str) -> bool:
    floor = sensitivity_of(note.entity)
    if target_kind in _AUTO_TARGETS and _floor_index(floor) <= _floor_index(_AUTO_FLOOR):
        return False
    return True


@dataclass(frozen=True)
class SendResult:
    ok: bool
    status: str                 # "sent" | "pending" | "blocked"
    note_id: str
    target: str
    target_kind: str
    floor: str
    ledger_id: str
    reason: str = ""
    detail: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Transports
# --------------------------------------------------------------------------- #
def webhook_transport(url: str) -> Transport:
    def _send(payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:   # noqa: S310
            return {"ok": 200 <= resp.status < 300, "status_code": resp.status}
    return _send


def project_transport(project_dir: str | Path) -> Transport:
    """Drop the note into <project>/.aimli/notes/<id>.md — the per-project notes slot
    that `aimli sync` carries alongside context.md."""
    def _send(payload: dict) -> dict:
        slot = Path(project_dir) / ".aimli" / "notes"
        slot.mkdir(parents=True, exist_ok=True)
        path = slot / f"{payload['id']}.md"
        fm = json.dumps(payload["frontmatter"], indent=2)
        path.write_text(f"<!-- note from OMLi -->\n# {payload['title']}\n\n"
                        f"{payload['body']}\n\n<!-- frontmatter\n{fm}\n-->\n",
                        encoding="utf-8")
        return {"ok": True, "path": str(path)}
    return _send


def email_draft_transport(to: str, sender: Optional[Transport] = None) -> Transport:
    """Build a Gmail draft dict. The actual Gmail MCP send is a human/agent act, so this
    returns the draft for confirmation; `sender` (injectable) performs the real send when
    an agent wires the MCP tool. Never sends silently."""
    def _send(payload: dict) -> dict:
        draft = {"to": to, "subject": f"[OMLi note] {payload['title']}",
                 "body": payload["body"] or payload["distill"] or payload["title"]}
        if sender is not None:
            res = sender(draft)
            return {"ok": bool(res.get("ok")), "draft": draft, **res}
        return {"ok": True, "draft": draft, "confirmation_required": True}
    return _send


# --------------------------------------------------------------------------- #
# Connection-backed transports (Slack post / real SMTP send)
#
# These route through the scope-gated sender adapter (omli/connections/sender.py): the
# Connection Registry names the channel/recipient scope, the scope gate enforces it, secrets.py
# resolves the secret:// credential, and only a clean "allow" dispatches. They inherit this
# module's redact -> approve -> ledger chain unchanged: a Confidential note is blocked before
# transport, and an external send waits in the pending queue for a per-message human approval
# (Primitive 5 — nothing auto-sends). `sensitivity_tags` carries the note's floor into the gate
# so the connection's sensitivity_allowed is a second, independent fail-closed check.
# --------------------------------------------------------------------------- #
def connection_slack_transport(connection_id: str, channel: str, *,
                               sensitivity_tags: tuple[str, ...] = (),
                               registry_path: Optional[Path] = None,
                               senders=None, resolve=None) -> Transport:
    reg_path = registry_path or _default_registry_path()

    def _send(payload: dict) -> dict:
        connection = load_registry(reg_path).get(connection_id)
        action = ConnectionAction(connection_id, "post", path=channel,
                                  sensitivity_tags=tuple(sensitivity_tags))
        kwargs = {}
        if senders is not None:
            kwargs["senders"] = senders
        if resolve is not None:
            kwargs["resolve"] = resolve
        out = dispatch(connection, action, payload, **kwargs)
        return {"ok": out.ok, "decision": out.decision, "reason": out.reason, **out.detail}
    return _send


def connection_slack_reserve(connection_id: str, channel: str, placeholder: str, *,
                             sensitivity_tags: tuple[str, ...] = (),
                             registry_path: Optional[Path] = None,
                             senders=None, resolve=None):
    """Claim a message in `channel` and return its Slack `ts` — the correlation key.

    The companion to :func:`connection_slack_transport` for the round trip: it posts
    `placeholder` (never a question — see :mod:`omli.comms.roundtrip`), and the question is
    later edited into that same message via the transport's ``update_ts``. Reserving goes
    through the identical scope gate and credential resolution as any other post, because it
    IS an ordinary post — the channel grant it needs is exactly ``post``.

    Returns "" on any gate refusal or transport failure. The caller treats that as "no thread
    reserved" and carries on; losing the key must not cost the question.
    """
    reg_path = registry_path or _default_registry_path()

    def _reserve() -> str:
        connection = load_registry(reg_path).get(connection_id)
        action = ConnectionAction(connection_id, "post", path=channel,
                                  sensitivity_tags=tuple(sensitivity_tags))
        kwargs = {}
        if senders is not None:
            kwargs["senders"] = senders
        if resolve is not None:
            kwargs["resolve"] = resolve
        out = dispatch(connection, action, {"text": placeholder}, **kwargs)
        return str(out.detail.get("ts") or "") if out.ok else ""
    return _reserve


def connection_email_transport(connection_id: str, to: str, *,
                               from_addr: Optional[str] = None,
                               sensitivity_tags: tuple[str, ...] = (),
                               registry_path: Optional[Path] = None,
                               senders=None, resolve=None) -> Transport:
    reg_path = registry_path or _default_registry_path()

    def _send(payload: dict) -> dict:
        connection = load_registry(reg_path).get(connection_id)
        action = ConnectionAction(connection_id, "send-email", path=to,
                                  sensitivity_tags=tuple(sensitivity_tags))
        # An email needs a subject + a from-address the SMTP login uses; the note payload has
        # neither, so enrich a copy (never mutate the caller's dict).
        # Prefer an explicit subject (set at compose/approve for comms packs); else note title.
        subj = (payload.get("subject")
                or f"[OMLi note] {payload.get('title') or ''}".strip()
                or "(no subject)")
        enriched = {**payload,
                    "subject": subj,
                    "body": payload.get("body") or payload.get("distill") or payload.get("title") or ""}
        if from_addr:
            enriched["from"] = from_addr
        ccs = [str(c).strip() for c in (payload.get("cc") or []) if str(c).strip()]
        if ccs:
            from omli.connections.scope_gate import connection_scope_gate
            for cc in ccs:
                cc_action = ConnectionAction(
                    connection_id, "send-email", path=cc,
                    sensitivity_tags=tuple(sensitivity_tags),
                )
                cc_dec = connection_scope_gate(cc_action, connection)
                if cc_dec.decision != "allow":
                    return {
                        "ok": False,
                        "decision": cc_dec.decision,
                        "reason": f"cc denied: {cc}: {cc_dec.reason}",
                    }
            enriched["cc"] = ccs
        kwargs = {}
        if senders is not None:
            kwargs["senders"] = senders
        if resolve is not None:
            kwargs["resolve"] = resolve
        out = dispatch(connection, action, enriched, **kwargs)
        return {"ok": out.ok, "decision": out.decision, "reason": out.reason, **out.detail}
    return _send


# --------------------------------------------------------------------------- #
# Core send
# --------------------------------------------------------------------------- #
def send_note(note: Note, *, target: str, target_kind: str, transport: Transport,
              root: Optional[Path] = None, approve: bool = False,
              now: Optional[str] = None, route_meta: Optional[dict] = None) -> SendResult:
    ts = now or _now()
    lid = _ledger_id(note.id, target, ts)
    floor = sensitivity_of(note.entity)

    def _log(status: str, reason: str, detail: dict) -> SendResult:
        _append(_ledger_path(root), {
            "ledger_id": lid, "ts": ts, "note_id": note.id, "target": target,
            "target_kind": target_kind, "floor": floor, "status": status,
            "reason": reason})
        return SendResult(ok=(status == "sent"), status=status, note_id=note.id,
                          target=target, target_kind=target_kind, floor=floor,
                          ledger_id=lid, reason=reason, detail=detail)

    allowed, reason = redact_gate(note)
    if not allowed:
        return _log("blocked", reason, {})

    if requires_approval(note, target_kind) and not approve:
        # `route` is opaque to send_note — it lets a later approver rebuild the exact transport
        # (which connection / channel / recipient) without send_note knowing any transport shape.
        _append(_pending_path(root), {
            "ledger_id": lid, "ts": ts, "note_id": note.id, "target": target,
            "target_kind": target_kind, "floor": floor,
            "route": route_meta or {}, "payload": note_payload(note)})
        return _log("pending", "awaiting human approval", {})

    detail = transport(note_payload(note))
    if not detail.get("ok"):
        return _log("blocked", f"transport failed: {detail}", detail)
    return _log("sent", "", detail)


# -- convenience wrappers ---------------------------------------------------- #
def send_to_project(note: Note, project: str, project_dir: str | Path, *,
                    root: Optional[Path] = None, approve: bool = False) -> SendResult:
    return send_note(note, target=f"project:{project}", target_kind="project",
                     transport=project_transport(project_dir), root=root, approve=approve)


def send_to_webhook(note: Note, url: str, *, transport: Optional[Transport] = None,
                    root: Optional[Path] = None, approve: bool = False) -> SendResult:
    return send_note(note, target=f"webhook:{url}", target_kind="webhook",
                     transport=transport or webhook_transport(url), root=root,
                     approve=approve)


def send_to_email(note: Note, to: str, *, sender: Optional[Transport] = None,
                  root: Optional[Path] = None, approve: bool = False) -> SendResult:
    return send_note(note, target=f"email:{to}", target_kind="email",
                     transport=email_draft_transport(to, sender), root=root,
                     approve=approve)


def send_to_slack(note: Note, connection_id: str, channel: str, *,
                  registry_path: Optional[Path] = None, senders=None, resolve=None,
                  root: Optional[Path] = None, approve: bool = False) -> SendResult:
    """Queue (then, on approval, post) a note to a Slack channel via a governed connection.
    Always requires human approval — slack is not an auto-target."""
    floor = sensitivity_of(note.entity)
    transport = connection_slack_transport(
        connection_id, channel, sensitivity_tags=(floor,),
        registry_path=registry_path, senders=senders, resolve=resolve)
    route = {"kind": "slack", "connection_id": connection_id, "channel": channel, "floor": floor}
    return send_note(note, target=f"slack:{connection_id}:{channel}", target_kind="slack",
                     transport=transport, root=root, approve=approve, route_meta=route)


def send_to_email_smtp(note: Note, connection_id: str, to: str, *,
                       from_addr: Optional[str] = None, registry_path: Optional[Path] = None,
                       senders=None, resolve=None, root: Optional[Path] = None,
                       approve: bool = False) -> SendResult:
    """Queue (then, on approval, SMTP-send) a note to a recipient via a governed connection.
    The real outbound actuator (distinct from send_to_email's Gmail-draft path). Always requires
    human approval — smtp is not an auto-target."""
    floor = sensitivity_of(note.entity)
    transport = connection_email_transport(
        connection_id, to, from_addr=from_addr, sensitivity_tags=(floor,),
        registry_path=registry_path, senders=senders, resolve=resolve)
    route = {"kind": "smtp", "connection_id": connection_id, "to": to,
             "from_addr": from_addr, "floor": floor}
    return send_note(note, target=f"email-smtp:{connection_id}:{to}", target_kind="email_smtp",
                     transport=transport, root=root, approve=approve, route_meta=route)


def send_to_email_graph(note: Note, connection_id: str, to: str, *,
                        from_addr: Optional[str] = None, registry_path: Optional[Path] = None,
                        senders=None, resolve=None, root: Optional[Path] = None,
                        approve: bool = False,
                        attachments: Optional[list[dict]] = None,
                        subject: Optional[str] = None,
                        chain_id: Optional[str] = None,
                        cc: Optional[list[str]] = None) -> SendResult:
    """Queue (then, on approval, Graph-send) a note via a governed graph-mail connection.

    Same governed chain as send_to_email_smtp — only the wire differs (Microsoft Graph sendMail
    with an app-only token instead of smtplib). Kept a separate entry point so the ledger route
    records which transport actually carried the message, rather than claiming 'smtp' for a send
    that never touched SMTP. Always requires human approval — mail is not an auto-target.

    ``attachments`` is a list of ``{path, name?, content_type?}`` stored on the pending route
    and merged into the wire payload only at approve time (never auto-sent with the queue step).
    ``chain_id`` links this send into :mod:`omli.comms.chain` for Slack notify on delivery.
    """
    floor = sensitivity_of(note.entity)
    transport = connection_email_transport(
        connection_id, to, from_addr=from_addr, sensitivity_tags=(floor,),
        registry_path=registry_path, senders=senders, resolve=resolve)
    route: dict = {"kind": "graph-mail", "connection_id": connection_id, "to": to,
                   "from_addr": from_addr, "floor": floor}
    if attachments:
        route["attachments"] = list(attachments)
    if subject:
        route["subject"] = subject
    if chain_id:
        route["chain_id"] = chain_id
    if cc:
        route["cc"] = [str(c).strip() for c in cc if str(c).strip()]
    return send_note(note, target=f"email-graph:{connection_id}:{to}", target_kind="email_graph",
                     transport=transport, root=root, approve=approve, route_meta=route)


def approve_pending(ledger_id: str, transport: Transport, *,
                    root: Optional[Path] = None, by: str = "") -> SendResult:
    """Approve a queued send and execute it now. Looks the pending row up by ledger id.

    `by` names the human who approved. It is recorded on the ledger row in its own `by` field —
    not only inside the prose `reason` — so "under which approval did this leave the hub?" is
    answerable by reading the trail rather than by parsing English. A rejection has always been
    attributable; without this an approved send was not, which is the wrong way round: the
    attributable act should be the one that actually emits.
    """
    row = next((p for p in _read(_pending_path(root)) if p["ledger_id"] == ledger_id), None)
    if row is None:
        raise LookupError(f"no pending send {ledger_id!r}")
    ts = _now()
    # Merge route-only extras (e.g. attachments) into the note payload before the wire —
    # attachments are not part of the note body; they ride on the pending route meta.
    payload = dict(row.get("payload") or {})
    route = row.get("route") or {}
    if route.get("attachments"):
        payload["attachments"] = list(route["attachments"])
    if route.get("subject"):
        payload["subject"] = route["subject"]
    if route.get("cc"):
        payload["cc"] = list(route["cc"])
    detail = transport(payload)
    status = "sent" if detail.get("ok") else "blocked"
    reason = f"human-approved{f' by {by}' if by else ''}"
    _append(_ledger_path(root), {
        "ledger_id": ledger_id, "ts": ts, "note_id": row["note_id"],
        "target": row["target"], "target_kind": row["target_kind"],
        "floor": row["floor"], "status": status, "reason": reason, "by": by})
    result = SendResult(ok=(status == "sent"), status=status, note_id=row["note_id"],
                        target=row["target"], target_kind=row["target_kind"],
                        floor=row["floor"], ledger_id=ledger_id, reason=reason, detail=detail)
    # Best-effort chain notify (Slack). Never fail the approve if notify fails.
    try:
        from omli.comms.chain import on_send_result
        on_send_result(result, route=route, root=root)
    except Exception:  # noqa: BLE001
        pass
    return result


def rebuild_transport(route: dict, *, registry_path: Optional[Path] = None,
                      senders=None, resolve=None) -> Transport:
    """Reconstruct the exact connection-backed Transport for a queued comms send from the opaque
    `route` metadata stored on its pending row (used by the approval surface). Raises on a route
    it does not know how to rebuild."""
    tags = (route["floor"],) if route.get("floor") else ()
    kind = route.get("kind")
    if kind == "slack":
        return connection_slack_transport(route["connection_id"], route["channel"],
                                          sensitivity_tags=tags, registry_path=registry_path,
                                          senders=senders, resolve=resolve)
    if kind in ("smtp", "graph-mail"):
        # Both mail kinds rebuild identically — connection_email_transport is transport-agnostic
        # and dispatch() selects the wire from the connection's own target.kind.
        # Attachments stay on the pending row route and are merged in approve_pending.
        return connection_email_transport(route["connection_id"], route["to"],
                                          from_addr=route.get("from_addr"), sensitivity_tags=tags,
                                          registry_path=registry_path, senders=senders,
                                          resolve=resolve)
    raise ValueError(f"cannot rebuild transport for route kind {kind!r}")


def approve_pending_route(ledger_id: str, *, registry_path: Optional[Path] = None,
                          senders=None, resolve=None, root: Optional[Path] = None,
                          by: str = "") -> SendResult:
    """Approve a queued *connection-backed* send: rebuild its transport from the stored route and
    execute it (still scope-gated + credential-resolved inside the transport). `by` is the
    approving human, recorded on the ledger row."""
    row = next((p for p in _read(_pending_path(root)) if p["ledger_id"] == ledger_id), None)
    if row is None:
        raise LookupError(f"no pending send {ledger_id!r}")
    transport = rebuild_transport(row.get("route") or {}, registry_path=registry_path,
                                  senders=senders, resolve=resolve)
    return approve_pending(ledger_id, transport, root=root, by=by)


def reject_pending(ledger_id: str, *, reason: str = "", root: Optional[Path] = None,
                   by: str = "") -> SendResult:
    """Human rejection of a queued send — an append-only ledger event; the note never leaves the
    hub. (Primitive 4: a status change is a new event, never a mutation of the pending row.)"""
    row = next((p for p in _read(_pending_path(root)) if p["ledger_id"] == ledger_id), None)
    if row is None:
        raise LookupError(f"no pending send {ledger_id!r}")
    ts = _now()
    detail_reason = f"human-rejected{f' by {by}' if by else ''}{f': {reason}' if reason else ''}"
    _append(_ledger_path(root), {
        "ledger_id": ledger_id, "ts": ts, "note_id": row["note_id"],
        "target": row["target"], "target_kind": row["target_kind"],
        "floor": row["floor"], "status": "rejected", "reason": detail_reason, "by": by})
    return SendResult(ok=False, status="rejected", note_id=row["note_id"],
                      target=row["target"], target_kind=row["target_kind"],
                      floor=row["floor"], ledger_id=ledger_id, reason=detail_reason)
