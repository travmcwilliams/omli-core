"""Routes for the /comms page — the human surface over the governed outbound sender.

This surface is a THIN front-end over `omli.notes.send`. Composing a message here calls the
same `send_to_slack` / `send_to_email_smtp` wrappers a script would call, which means the page
inherits — and cannot bypass — the whole chain those wrappers already enforce:

    redact gate (Confidential floor) -> approval queue -> connection scope gate -> credential
    resolution -> the wire -> an append-only ledger row

Three deliberate refusals keep this from becoming a second send path:

  1. The page never calls `omli.connections.sender.dispatch` and never builds a Transport.
     It calls the wrappers only. A route kind this module does not know is refused, not
     improvised.
  2. The page never passes `approve=True`. Every composed message lands in the pending queue
     and waits for a human. The composer and the approver are two acts on one trail, even when
     they are the same person a second apart.
  3. Approve/reject are NOT reimplemented here. The page posts to the existing
     `/api/notes/outbox/{approve,reject}` endpoints, so there is exactly one approval path in
     the process regardless of which page the human is looking at.

Where the send targets come from (Primitive 1): the route list is DERIVED from the Connection
Registry's selected resources, never typed by the user and never named in this file. An address
or channel the registry has not ticked cannot be chosen here, because it is never offered — the
scope gate would deny it anyway, so the UI simply agrees with the gate up front rather than
letting a human compose a message destined to be refused. That also means this module contains
no concrete channel, address, or connection id.

Scope (decision d9, 2026-07-27, docs/deliverables/OMLi_Decisions_2026-07-27.html): the messaging
connections that ALREADY EXIST in the registry — Slack, SMTP, and the graph-mail wire to the same
recipient addresses. Teams is deliberately absent, not forgotten: it would be a new external
connection kind needing its own registry entry, credential and human approval, which is exactly
what d9 declined, and it is tracked as its own build candidate. `/api/comms/routes` reports it as
an unavailable kind WITH that reason, so the page is honest about the gap instead of silently
implying the offered routes are the whole world.

Kept out of server.py as an APIRouter (the backlog/lessons/imagegen precedent); the auth-gate
middleware covers every route here, and the acting human is read from `request.state.user`.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.connections.schema import load_registry
from omli.notes.send import (
    _default_registry_path,
    list_pending,
    read_ledger,
    send_to_email_graph,
    send_to_email_smtp,
    send_to_slack,
)

_REPO = Path(__file__).resolve().parents[2]
_COMMS_PAGE = _REPO / "warehouse" / "comms.html"

#: Test seam: tests monkeypatch this to point at a fixture registry.
REGISTRY_PATH: Optional[Path] = None

#: Registry target kinds this page can compose for, mapped to the operation a send needs on a
#: selected resource row. A kind absent here is not offered — the page refuses rather than
#: inventing a transport (see module docstring, refusal 1).
_SENDABLE_KINDS = {"slack": "post", "smtp": "send-email", "graph-mail": "send-email"}

#: Which wrapper carries which kind. The page picks a wrapper by kind and nothing else — it
#: never builds a Transport, so `dispatch` chooses the actual wire from the connection itself.
_SENDERS = {"slack": send_to_slack, "smtp": send_to_email_smtp,
            "graph-mail": send_to_email_graph}

#: Kinds a human may reasonably expect on a comms page but which do not exist as connections
#: yet. Reported to the UI with the reason, so the absence is legible rather than mysterious.
_UNAVAILABLE_KINDS = (
    {"kind": "teams",
     "why": "Teams is not a Connection Registry kind yet. It needs its own registry entry, "
            "credential and human approval (decision d9, 2026-07-27) and is tracked as "
            "backlog item blg-e4a7cc504dbd."},
)

#: Only these registry lifecycle states may be sent through from the UI. A draft registry is
#: the one shipped in-repo today, so it is included; a deprecated one is not.
_LIVE_STATUSES = ("draft", "staging", "production")

router = APIRouter()


def _registry_path() -> Path:
    """The registry the page reads. Honors the module test seam, else the same default
    `omli.notes.send` transports resolve against — one registry, one answer."""
    return Path(REGISTRY_PATH) if REGISTRY_PATH else _default_registry_path()


def _actor(request: Request) -> str:
    return getattr(getattr(request.state, "user", None), "username", "") or ""


def _routes() -> list[dict]:
    """Every send route the registry currently GRANTS, as flat UI options.

    One option per (connection, selected resource) pair that carries the operation its kind
    needs. Unticked rows are absent by construction — this is the default-deny selection
    checklist rendered as a dropdown.
    """
    registry = load_registry(_registry_path())
    if registry.metadata.status not in _LIVE_STATUSES:
        return []
    out: list[dict] = []
    for entry in registry.connections:
        kind = entry.target.kind
        needed = _SENDABLE_KINDS.get(kind)
        if not needed:
            continue
        for resource in entry.selection.selected_resources():
            if needed not in resource.operations:
                continue
            out.append({
                "route_id": f"{kind}:{entry.connection_id}:{resource.id}",
                "kind": kind,
                "connection_id": entry.connection_id,
                "target": resource.id,
                "label": resource.label or resource.id,
                "operation": needed,
                # What the human is allowed to send at — the transport re-checks this, but
                # showing it means the floor is visible before composing, not after a refusal.
                "sensitivity_allowed": list(entry.target.sensitivity_allowed),
                "principal": entry.target.principal,
            })
    return out


def _route_by_id(route_id: str) -> Optional[dict]:
    return next((r for r in _routes() if r["route_id"] == route_id), None)


@router.get("/comms")
def comms_page():
    """The comms surface: compose an outbound message, then approve it on the same trail.

    The desk persona is baked into the HTML (name/role/status) so first paint never depends
    on a client fetch. Live queue counts still refresh over the API after load.
    """
    from html import escape as html_escape

    from fastapi.responses import HTMLResponse

    from omli.comms.desk import DeskPackError, desk_snapshot
    from omli.viz.server import _decisions_store, _notes_root

    html = _COMMS_PAGE.read_text(encoding="utf-8")
    try:
        snap = desk_snapshot(store=_decisions_store(), notes_root=_notes_root())
        boot_obj: dict = {"ok": True, **snap.to_dict()}
        p = snap.persona
        # Server-side first paint — works even if every browser fetch fails.
        html = html.replace(
            'id="deskEmoji">?</div>',
            f'id="deskEmoji">{html_escape(p.emoji)}</div>', 1)
        html = html.replace(
            'id="deskName">loading desk...</div>',
            f'id="deskName">{html_escape(p.name)}</div>', 1)
        html = html.replace(
            'id="deskRole"></div>',
            f'id="deskRole">{html_escape(p.role)}</div>', 1)
        html = html.replace(
            'id="deskTag"></div>',
            f'id="deskTag">{html_escape(p.tagline)}</div>', 1)
        html = html.replace(
            'class="status idle" id="deskStatus">...</div>',
            f'class="status {html_escape(snap.status_key)}" id="deskStatus">'
            f'{html_escape(snap.status_line)}</div>', 1)
        html = html.replace(
            'id="cQ">-</strong>',
            f'id="cQ">{snap.pending_questions}</strong>', 1)
        html = html.replace(
            'id="cS">-</strong>',
            f'id="cS">{snap.pending_sends}</strong>', 1)
        html = html.replace(
            'id="cPack">-</strong>',
            f'id="cPack">{html_escape(p.pack_id)} {html_escape(p.pack_version)}</strong>', 1)
    except (DeskPackError, OSError, ValueError) as exc:
        boot_obj = {"ok": False, "error": str(exc)}

    boot = json.dumps(boot_obj, ensure_ascii=False)
    marker = "/*__COMMS_DESK_BOOT__*/"
    if marker in html:
        html = html.replace(marker, f"window.__COMMS_DESK_BOOT__ = {boot};")
    else:
        html = html.replace(
            "</body>",
            f"<script>window.__COMMS_DESK_BOOT__ = {boot};</script>\n</body>",
            1,
        )
    return HTMLResponse(html, media_type="text/html; charset=utf-8")


@router.get("/api/comms/routes")
def api_comms_routes():
    """The send routes the Connection Registry grants, plus the kinds it deliberately does not."""
    try:
        routes = _routes()
    except (OSError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": f"registry unreadable: {exc}"},
                            status_code=500)
    return JSONResponse({"ok": True, "count": len(routes), "routes": routes,
                         "unavailable": list(_UNAVAILABLE_KINDS)})


@router.get("/api/comms/desk")
def api_comms_desk():
    """The desk persona plus live queue depths — header fuel for the /comms page.

    Persona text is pack data (``packs/comms_desk.yaml``). Counts are derived from the
    outbox pending list and the session-question Spec chain (no second bookkeeping).
    """
    from omli.comms.desk import DeskPackError, desk_snapshot
    from omli.viz.server import _decisions_store, _notes_root

    try:
        snap = desk_snapshot(store=_decisions_store(), notes_root=_notes_root())
    except DeskPackError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **snap.to_dict()})


@router.get("/api/comms/questions")
def api_comms_questions():
    """Session questions still open — same list the brain cockpit surfaces.

    Derived from the artifact chain alone. Answering uses POST /api/cockpit/answer so there
    is still one write path with Slack.
    """
    from omli.viz.cockpit import pending_view
    from omli.viz.server import _decisions_store

    items = pending_view(_decisions_store())
    return JSONResponse({"ok": True, "count": len(items), "pending": items})


@router.get("/api/comms/trail")
def api_comms_trail(limit: int = 200):
    """The append-only trail: what was sent, to whom, and under which approval.

    Ledger rows newest-first, each joined to its queued row so the concrete destination (which
    channel / which address) is legible rather than only the opaque target string. `by` is the
    human who approved or rejected; on a row that never needed a human it is simply absent.
    """
    from omli.viz.server import _notes_root
    root = _notes_root()
    queued = {p["ledger_id"]: p for p in _read_pending_rows(root)}
    rows = []
    for row in reversed(read_ledger(root)):
        route = (queued.get(row.get("ledger_id")) or {}).get("route") or {}
        rows.append({
            "ledger_id": row.get("ledger_id"), "ts": row.get("ts"),
            "note_id": row.get("note_id"), "status": row.get("status"),
            "target": row.get("target"), "target_kind": row.get("target_kind"),
            "floor": row.get("floor"), "reason": row.get("reason") or "",
            "by": row.get("by") or "",
            "route": route,
            "title": ((queued.get(row.get("ledger_id")) or {}).get("payload") or {}).get(
                "title", ""),
        })
        if len(rows) >= max(1, limit):
            break
    return JSONResponse({"ok": True, "count": len(rows), "trail": rows,
                         "pending": len(list_pending(root))})


def _read_pending_rows(root) -> list[dict]:
    """Every queued row ever written, resolved or not — the trail needs the route of a send
    that has already gone out, which `list_pending` (correctly) filters away."""
    from omli.notes.send import _pending_path, _read
    return _read(_pending_path(root))


@router.post("/api/comms/send")
async def api_comms_send(request: Request):
    """Compose a message and QUEUE it through the existing gated sender.

    Never sends outright: no `approve=True` anywhere on this path. The reply reports the queued
    status so the page can say "waiting for approval" honestly instead of implying delivery.
    """
    from omli.notes.store import make_note, save_note
    from omli.viz.server import _notes_root

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}

    title = str(body.get("title") or "").strip()
    if not title:
        return JSONResponse({"ok": False, "error": "title required"}, status_code=400)
    route_id = str(body.get("route_id") or "").strip()
    if not route_id:
        return JSONResponse({"ok": False, "error": "route_id required"}, status_code=400)
    route = _route_by_id(route_id)
    if route is None:
        # Not offered => not granted. Refuse rather than construct a target the registry has
        # not ticked; the scope gate would deny it, and guessing here would be the second
        # send path this module exists to avoid.
        return JSONResponse(
            {"ok": False, "error": "unknown or ungranted route — the Connection Registry does "
                                   "not offer this target"}, status_code=400)

    owner = _actor(request) or "unassigned"
    note = make_note(
        title,
        body=str(body.get("body") or ""),
        distill=str(body.get("distill") or ""),
        project=str(body.get("project") or ""),
        kind="comms",
        owner=owner,
        sensitivity=str(body.get("sensitivity") or ""),
    )
    root = _notes_root()
    # Persistence before emission: the note exists on disk before anything is queued, so a
    # ledger row can never name a note that was never written.
    await asyncio.to_thread(save_note, note, root)

    sender = _SENDERS.get(route["kind"])
    if sender is None:  # pragma: no cover - _SENDABLE_KINDS and _SENDERS are edited together
        return JSONResponse({"ok": False, "error": f"no sender for kind {route['kind']!r}"},
                            status_code=400)
    # Note the absent `approve=` argument: this path can only ever queue (refusal 2).
    result = await asyncio.to_thread(
        sender, note, route["connection_id"], route["target"],
        registry_path=_registry_path(), root=root)

    return JSONResponse({"ok": result.status != "blocked", "status": result.status,
                         "ledger_id": result.ledger_id, "note_id": note.id,
                         "target": result.target, "floor": result.floor,
                         "reason": result.reason})
