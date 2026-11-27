"""FastAPI server for the Warehouse Control Room.

Serves the static GUI and exposes the REAL run as data:

    GET  /                 -> warehouse/index.html
    GET  /api/artifacts    -> the durable, persisted artifacts (read-only)
    GET  /api/run          -> compute one full run, return the event script as JSON
    GET  /api/stream       -> Server-Sent Events: the same real events, trickled out
                              so the floor animates live (delay=<seconds> to pace)

Run it:
    python -m omli.viz            # then open http://127.0.0.1:8077/

Nothing here orchestrates the core — it observes a run and streams the EventBus.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from omli import metrics
from omli.logdb.runtime import get_runtime_logger, start_runtime_logger
from omli.flow.codegen import FlowCodegenError, generate_python
from omli.flow.models import FlowGraph
from omli.flow.palette import load_palette
from omli.flow.store import list_flows, load_flow, save_flow
from omli.viz.claude_cli import enforce_no_api, subscription_env
from omli.viz.harness import RunHarness
from omli.viz.project import (
    build_context_export,
    build_project_profile,
    build_specs_export,
    families_with_health,
)
from omli.viz.topology import build_family_metrics, build_topology, recent_commits

_REPO = Path(__file__).resolve().parents[2]
_INDEX = _REPO / "warehouse" / "index.html"
_FLOWBOARD = _REPO / "warehouse" / "flowboard.html"
_PROJECT_PAGE = _REPO / "warehouse" / "project.html"
_COMPONENT_PAGE = _REPO / "warehouse" / "component.html"
_MINDMAP_PAGE = _REPO / "warehouse" / "mindmap.html"
_ROADMAP_PAGE = _REPO / "warehouse" / "roadmap.html"
_OMLION_PAGE = _REPO / "warehouse" / "omlion.html"
_RIGOR_RAIL_PAGE = _REPO / "warehouse" / "rigor_rail.html"
_CONTEXT_PAGE = _REPO / "warehouse" / "context.html"
_TREE_PAGE = _REPO / "warehouse" / "tree.html"
_TREE_PROJECT_PAGE = _REPO / "warehouse" / "tree_project.html"
_CONVERSE_PAGE = _REPO / "warehouse" / "converse.html"
_THEATER_PAGE = _REPO / "warehouse" / "theater.html"
_NEW_PAGE = _REPO / "warehouse" / "new.html"
_COT_PAGE = _REPO / "warehouse" / "cot.html"
_DECISIONS_PAGE = _REPO / "warehouse" / "decisions.html"
_ACTIVITY_PAGE = _REPO / "warehouse" / "activity.html"
_CICD_PAGE = _REPO / "warehouse" / "cicd.html"
_ASSETS = _REPO / "warehouse" / "assets"          # vendored static assets (icon gallery, …)
_TABLER_DIR = _ASSETS / "icons" / "tabler"         # Tabler outline SVGs (MIT)
_FAVICON = _ASSETS / "favicon.svg"                 # brain glyph on the dark panel bg
_LOGIN_PAGE = _REPO / "warehouse" / "login.html"
_ADMIN_PAGE = _REPO / "warehouse" / "admin.html"
_CONNECTIONS_PAGE = _REPO / "warehouse" / "connections.html"
_INTAKE_PAGE = _REPO / "warehouse" / "intake.html"
_DUMP_PAGE = _REPO / "warehouse" / "dump.html"
_PERFORMANCE_PAGE = _REPO / "warehouse" / "performance.html"
_LOGS_PAGE = _REPO / "warehouse" / "logs.html"
_COMPOST_PAGE = _REPO / "warehouse" / "compost.html"
_NOTES_PAGE = _REPO / "warehouse" / "notes.html"
_OUTBOX_PAGE = _REPO / "warehouse" / "notes_outbox.html"

# OMLi never uses the metered Anthropic API: strip the API-key env vars for the whole
# server process at import time, so every Claude path (headless, terminal, PTY, or the
# Agent SDK) can only authenticate with the interactive subscription login.
enforce_no_api()

app = FastAPI(title="OMLi Warehouse Control Room")
# Allow the GUI to connect even when opened from file:// (EchoSource honors CORS).
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)
# Serve vendored static assets (e.g. /assets/icons/tabler/brain.svg) read-only.
if _ASSETS.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_ASSETS)), name="assets")

_harness = RunHarness()

# Admin user-management API (guarded by the gate middleware + per-route require_admin).
from omli.identity.admin_routes import router as _admin_router  # noqa: E402
app.include_router(_admin_router)

# Live processes page — OS process table + OMLi running-work aggregate (guarded by the
# same gate middleware; kills are additionally admin-only inside the router).
from omli.viz.procs_routes import router as _procs_router  # noqa: E402
app.include_router(_procs_router)

# Lessons review queue (Loop 1) — Reflector suggestions decided by humans, append-only.
from omli.viz.lessons_routes import router as _lessons_router  # noqa: E402
app.include_router(_lessons_router)

# Close-the-Loops program tree — live status nodes from the plan-of-record roadmap.
from omli.viz.program_routes import router as _program_router  # noqa: E402
app.include_router(_program_router)

# Attention rollup — every human queue (lessons, staging drafts, findings, issues).
from omli.viz.attention_routes import router as _attention_router  # noqa: E402
app.include_router(_attention_router)

# Repos 3D — rotatable WebGL constellations of every registered repository (read-only).
from omli.viz.repos3d_routes import router as _repos3d_router  # noqa: E402
app.include_router(_repos3d_router)

# Git Tree — active branch topology (3D + static 2D) for a chosen repo (read-only).
from omli.viz.gittree_routes import router as _gittree_router  # noqa: E402
app.include_router(_gittree_router)

# Radiator — compressed topology template (prototype). Orbit stays the home floor.
from omli.viz.radiator_routes import router as _radiator_router  # noqa: E402
app.include_router(_radiator_router)

# Intake backlog — per-project idea backlogs from the dump promote step + roadmap builds.
from omli.viz import backlog_routes as _backlog_routes  # noqa: E402
app.include_router(_backlog_routes.router)


# SSH access monitor — who's connected over SSH, live session activity, auth history
# (read-only host telemetry, same family as /performance and /processes).
from omli.viz import sshmon_routes as _sshmon_routes  # noqa: E402
app.include_router(_sshmon_routes.router)

# Sessions board — live Claude terminals (running / awaiting-input) + per-cwd git state
# (uncommitted / unpushed / waiting-to-merge) + a short history of recent closed sessions;
# each open session can be reopened with its context via `claude --resume`.
from omli.viz import sessions_routes as _sessions_routes  # noqa: E402
app.include_router(_sessions_routes.router)


# Inline RAG for forms — as-you-type retrieval list (cheap) + opt-in gated summary.
# Reusable across every form page via warehouse/assets/js/rag-inline.js.
from omli.viz import rag_routes as _rag_routes  # noqa: E402
app.include_router(_rag_routes.router)


# Memory-recall timeline — per-task view of the recorded `retrieved` events
# (what each task queried and remembered; read-only over var/events/).
from omli.viz import recall_routes as _recall_routes  # noqa: E402
app.include_router(_recall_routes.router)

# Emergence observatory — read-only view of recorded system-level motifs
# (stable / emerging / decaying). Never runs the reducer and never auto-tunes.
from omli.viz import emergence_routes as _emergence_routes  # noqa: E402
app.include_router(_emergence_routes.router)

# Image generation — a thin browser front-end over `python -m omli.imagegen`: local (free,
# GPU) and hosted (paid, gated) backends behind the same pre-gate + append-only spend ledger.
from omli.viz import imagegen_routes as _imagegen_routes  # noqa: E402
app.include_router(_imagegen_routes.router)

# Asset Lab — Studio texture/creature testing (recipes, tile QC, library promote).
# Generation still goes through imagegen; this router only adds Lab surfaces over the pack.
from omli.viz import assetlab_routes as _assetlab_routes  # noqa: E402
app.include_router(_assetlab_routes.router)

# Mesh Lab — image → GLB for Blender / Unreal (pack: packs/meshlab.yaml).
from omli.viz import meshlab_routes as _meshlab_routes  # noqa: E402
app.include_router(_meshlab_routes.router)

# Cut Lab — eyedropper band samples + smart cutout for turnaround plates.
from omli.viz import cutlab_routes as _cutlab_routes  # noqa: E402
app.include_router(_cutlab_routes.router)

# Voice Lab — review a short for spoken parts, write a script, mux local TTS.
from omli.viz import voicelab_routes as _voicelab_routes  # noqa: E402
app.include_router(_voicelab_routes.router)

# Reel Lab — storyboard a clip library into a reel and render it (human-gated).
from omli.viz import reellab_routes as _reellab_routes  # noqa: E402
app.include_router(_reellab_routes.router)

# Edit Lab — layered timeline editor: keyframes, masks, two render lanes.
from omli.viz import editlab_routes as _editlab_routes  # noqa: E402
app.include_router(_editlab_routes.router)



# Anim Lab and Tree Lab routes omitted from this bundle (game labs are not shipped here).

# Comms — compose an outbound message over the SAME gated sender the outbox approves, with the
# route list derived from the Connection Registry's granted resources. Adds no second send path.
from omli.viz import comms_routes as _comms_routes  # noqa: E402
app.include_router(_comms_routes.router)


# live activity bus (beacons from any project) ------------------------------
_ACTIVITY_LOG = _REPO / "var" / "activity.jsonl"
_subscribers: set[asyncio.Queue] = set()
# live pipeline-event bus (a real bridge run's EventBus, forwarded over HTTP) -
_event_subscribers: set[asyncio.Queue] = set()
# Recent pipeline events, replayed to each new subscriber. Without this, a component
# page opened after a run shows zeros forever — the stream was live-only, so history
# was invisible (in-memory only; a server restart starts empty).
from collections import OrderedDict, deque  # noqa: E402

_event_ring: deque = deque(maxlen=400)
# live mind-map edit bus: attribution events, fanned out per open canvas --------
_mindmap_subscribers: set[asyncio.Queue] = set()
# live presence: who is on which surface right now (ephemeral, in-memory only) ---
from omli.identity.presence import PresenceRegistry  # noqa: E402
_presence = PresenceRegistry()
_presence_subscribers: set[asyncio.Queue] = set()


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _broadcast_mindmap_event(rec: dict) -> None:
    for q in list(_mindmap_subscribers):
        try:
            q.put_nowait(rec)
        except Exception:
            pass


def _append_activity(rec: dict, actor: str | None = None) -> None:
    if actor:
        rec.setdefault("actor", actor)
    rec.setdefault("ts", _utcnow_iso())  # time axis for the live project monitor
    try:
        _ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _ACTIVITY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _recent_activity(n: int = 20) -> list[dict]:
    if not _ACTIVITY_LOG.exists():
        return []
    lines = _ACTIVITY_LOG.read_text(encoding="utf-8").splitlines()[-n:]
    out = []
    for ln in lines:
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
    return out


# --- authentication: the deterministic access pre-gate ----------------------
# Only the login page and the login API are reachable without a session. Local
# project beacons (loopback only) stay open so cross-process activity keeps
# flowing; everything else requires a logged-in user, and /api/admin/* requires
# the admin role. Same-origin cookies make CORS irrelevant here, so the existing
# permissive CORS (kept for the legacy file:// dev path) carries no credentials.
_PUBLIC_PATHS = {"/login", "/api/auth/login", "/api/auth/challenge",
                 "/api/auth/login-key", "/favicon.ico", "/api/icons"}
# Prefixes reachable without a session: vendored static assets (the login page renders
# from these) and their icon listing. All non-sensitive, read-only, no user data.
_PUBLIC_PREFIXES = ("/assets/",)
_LOOPBACK_BEACONS = {"/api/activity", "/api/event"}


def _is_loopback(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1", "localhost")


def _auth_disabled() -> bool:
    """True when OMLI_NO_AUTH is set — the sign-in gate is bypassed entirely.

    For trusted single-user local sessions only. Every request then runs as a
    synthetic local admin (``_DEV_USER``); unset the env var to restore the gate.
    """
    return os.environ.get("OMLI_NO_AUTH", "").strip().lower() in ("1", "true", "yes", "on")


# Synthetic identity used only when OMLI_NO_AUTH is set, so downstream code that
# reads request.state.user (attribution, admin routes, /api/auth/me) still works.
from omli.identity.store import User as _User  # noqa: E402

_DEV_USER = _User(
    uid="dev-local", username="dev", role="admin", disabled=False,
    algo="", iterations=0, salt="", pw_hash="", created_at="", updated_at="",
)


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    from omli.identity import auth as _auth
    path = request.url.path
    # Dev override: run as a local admin with no sign-in when OMLI_NO_AUTH is set.
    if _auth_disabled():
        request.state.user = _DEV_USER
        if path == "/login":
            return RedirectResponse(url="/", status_code=303)
        return await call_next(request)
    if path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    user = _auth.current_user(request)
    # Loopback beacons may post without a session (autonomous project emitters).
    if user is None and path in _LOOPBACK_BEACONS and _is_loopback(request):
        return await call_next(request)
    if user is None:
        if path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
        return RedirectResponse(url="/login", status_code=303)
    if path.startswith("/api/admin/") and user.role != "admin":
        return JSONResponse({"ok": False, "error": "admin only"}, status_code=403)
    request.state.user = user
    return await call_next(request)


def _metric_path(path: str) -> str:
    """Collapse a raw request path to a low-cardinality key for per-endpoint timing.

    Parametrised segments (numeric ids, long/uuid-ish tokens) become ``:id`` so
    ``/api/project/abc123/task`` and ``/api/project/def456/task`` share one series
    instead of exploding the timer registry with one entry per id.
    """
    parts = []
    for seg in path.split("/"):
        if seg and (seg.isdigit() or len(seg) >= 16 or any(c.isdigit() for c in seg) and len(seg) >= 8):
            parts.append(":id")
        else:
            parts.append(seg)
    return "/".join(parts) or "/"


@app.middleware("http")
async def _perf_timing(request: Request, call_next):
    """Layer-3 serving telemetry: count every request and time it, per normalised path.

    Registered after the auth gate so it wraps the whole stack — the latency it records is
    what the browser actually waits for. Best-effort: metrics never change the response.
    """
    import time as _t
    start = _t.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        # Never serve a stale page or JS/CSS module from the browser's heuristic cache:
        # StaticFiles/FileResponse send ETag + Last-Modified but no Cache-Control, so an
        # edited asset keeps serving old bytes until the heuristic freshness window lapses
        # (e.g. a new suggestion-box mount that silently never appears). `no-cache` forces
        # a conditional revalidation every time — still a cheap 304 when nothing changed.
        ctype = response.headers.get("content-type", "")
        if ctype.startswith(("text/html", "text/css",
                             "text/javascript", "application/javascript")):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response
    finally:
        try:
            dur_ms = (_t.perf_counter() - start) * 1000.0
            key = _metric_path(request.url.path)
            metrics.observe(f"http.latency:{key}", dur_ms)
            metrics.observe("http.latency", dur_ms)
            metrics.incr("http.request")
            if status >= 500:
                metrics.incr("http.error.5xx")
            elif status >= 400:
                metrics.incr("http.error.4xx")
            rt = get_runtime_logger()
            if rt is not None:  # durable access row alongside the in-memory metrics
                rt.log_request(request.method, request.url.path, status, dur_ms)
        except Exception:
            pass


# in-memory, best-effort login throttle: (username, ip) -> [recent failure times]
_login_fails: dict[tuple[str, str], list[float]] = {}
_THROTTLE_WINDOW_S = 300.0
_THROTTLE_MAX = 8


def _throttle_key(username: str, request: Request) -> tuple[str, str]:
    host = (request.client.host if request.client else "") or "?"
    return (username, host)


def _throttled(key: tuple[str, str]) -> bool:
    import time
    now = time.time()
    hits = [t for t in _login_fails.get(key, []) if now - t < _THROTTLE_WINDOW_S]
    _login_fails[key] = hits
    return len(hits) >= _THROTTLE_MAX


def _record_fail(key: tuple[str, str]) -> None:
    import time
    _login_fails.setdefault(key, []).append(time.time())


# in-memory, single-use key-auth challenges: challenge -> (username, ip, expiry).
# Ephemeral like presence/throttle — single-worker, never persisted (not workflow state).
_key_challenges: dict[str, tuple[str, str, float]] = {}
_KEY_CHALLENGE_TTL_S = 120.0


def _issue_key_challenge(username: str, request: Request) -> str:
    import time
    from omli.identity import keyauth as _keyauth
    now = time.time()
    for chal, (_, _, exp) in list(_key_challenges.items()):   # opportunistic purge
        if exp < now:
            _key_challenges.pop(chal, None)
    host = (request.client.host if request.client else "") or "?"
    challenge = _keyauth.issue_challenge()
    _key_challenges[challenge] = (username, host, now + _KEY_CHALLENGE_TTL_S)
    return challenge


def _consume_key_challenge(challenge: str, username: str) -> bool:
    """Single-use: pop the challenge (so it can never be replayed) and accept only if it
    was issued for this username and has not expired."""
    import time
    rec = _key_challenges.pop(challenge, None)
    if rec is None:
        return False
    issued_for, _host, expiry = rec
    return issued_for == username and time.time() <= expiry


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(_LOGIN_PAGE)


@app.get("/admin", response_model=None)
def admin_page(request: Request):
    user = getattr(request.state, "user", None)
    if user is None or user.role != "admin":
        return RedirectResponse(url="/", status_code=303)
    return FileResponse(_ADMIN_PAGE)


@app.post("/api/auth/login")
async def auth_login(request: Request) -> JSONResponse:
    from omli.identity import auth as _auth, sessions as _sessions
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    username = str((body or {}).get("username", "")).strip()
    password = str((body or {}).get("password", ""))
    key = _throttle_key(username, request)
    if _throttled(key):
        return JSONResponse({"ok": False, "error": "too many attempts, wait a few minutes"},
                            status_code=429)
    user = _auth.USERS.verify(username, password)
    if user is None:
        _record_fail(key)
        return JSONResponse({"ok": False, "error": "invalid credentials"}, status_code=401)
    _login_fails.pop(key, None)
    resp = JSONResponse({"ok": True, "user": user.public()})
    resp.set_cookie(
        _sessions.COOKIE_NAME, _sessions.issue(user.uid),
        httponly=True, samesite="lax", secure=bool(os.environ.get("OMLI_COOKIE_SECURE")),
        path="/", max_age=_sessions.DEFAULT_TTL_S,
    )
    return resp


@app.post("/api/auth/challenge")
async def auth_challenge(request: Request) -> JSONResponse:
    """Issue a single-use challenge for key-based login. Always returns a challenge (even
    for an unknown username) so it never reveals who has keys enrolled."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    username = str((body or {}).get("username", "")).strip()
    if not username:
        return JSONResponse({"ok": False, "error": "username required"}, status_code=400)
    challenge = _issue_key_challenge(username, request)
    return JSONResponse({"ok": True, "challenge": challenge,
                         "ttl_s": int(_KEY_CHALLENGE_TTL_S)})


@app.post("/api/auth/login-key")
async def auth_login_key(request: Request) -> JSONResponse:
    """Passwordless login by ed25519 challenge-response. The signed token (produced by the
    LocalSign tool from the user's off-repo private key) is verified against the user's
    enrolled PUBLIC keys; on success the SAME session cookie as password login is issued.
    Deterministic gate on both sides (single-use challenge, signature verify); fails closed.
    """
    from omli.identity import auth as _auth, keyauth as _keyauth, sessions as _sessions
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    username = str((body or {}).get("username", "")).strip()
    challenge = str((body or {}).get("challenge", ""))
    token = str((body or {}).get("token", ""))
    key = _throttle_key(username, request)
    if _throttled(key):
        return JSONResponse({"ok": False, "error": "too many attempts, wait a few minutes"},
                            status_code=429)
    # Consume the challenge FIRST (single-use) so a failed attempt still burns it.
    if not _consume_key_challenge(challenge, username):
        _record_fail(key)
        return JSONResponse({"ok": False, "error": "challenge expired or invalid"},
                            status_code=401)
    user = _keyauth.verify_login(_auth.USERS, username, challenge, token)
    if user is None:
        _record_fail(key)
        return JSONResponse({"ok": False, "error": "invalid signature"}, status_code=401)
    _login_fails.pop(key, None)
    resp = JSONResponse({"ok": True, "user": user.public()})
    resp.set_cookie(
        _sessions.COOKIE_NAME, _sessions.issue(user.uid),
        httponly=True, samesite="lax", secure=bool(os.environ.get("OMLI_COOKIE_SECURE")),
        path="/", max_age=_sessions.DEFAULT_TTL_S,
    )
    return resp


@app.post("/api/auth/logout")
def auth_logout() -> JSONResponse:
    from omli.identity import sessions as _sessions
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(_sessions.COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
def auth_me(request: Request) -> JSONResponse:
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "not authenticated"}, status_code=401)
    return JSONResponse({"ok": True, "user": user.public()})


@app.post("/api/auth/change-password")
async def auth_change_password(request: Request) -> JSONResponse:
    """Self-service password change: verify the current password, then set a new one.

    Deterministic gate on both sides — the new password is length-checked and the
    current one is verified before any write; the change is an appended password_set
    event (append-only, primitive 4), no different from an admin reset.
    """
    from omli.identity import auth as _auth
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    current = str((body or {}).get("current_password", ""))
    new = str((body or {}).get("new_password", ""))
    if len(new) < 8:
        return JSONResponse({"ok": False, "error": "new password must be at least 8 characters"},
                            status_code=400)
    if current == new:
        return JSONResponse({"ok": False, "error": "new password must differ from the current one"},
                            status_code=400)
    if _auth.USERS.verify(user.username, current) is None:
        return JSONResponse({"ok": False, "error": "current password is incorrect"},
                            status_code=403)
    _auth.USERS.set_password(user.uid, new)
    _append_activity({"project": "omli", "action": "password_changed", "status": "ok",
                      "detail": "changed own password", "ts": _utcnow_iso()},
                     actor=user.username)
    return JSONResponse({"ok": True})


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    """Brain-on-dark tab icon; browsers request this path with no <link> hint."""
    return FileResponse(_FAVICON, media_type="image/svg+xml")


def _engine_rows() -> dict:
    """The engine registry as the UI consumes it — see GET /api/engines."""
    from omli.engines.spec import ENGINES
    default, _employee = _interactive_engine_default()
    return {"ok": True, "default": default,
            "engines": [{"key": k, "label": spec.label, "cli": spec.cli}
                        for k, spec in ENGINES.items()]}


@app.get("/")
def index():
    """The Mind page, with the engine registry INLINED into the document.

    The terminal buttons are generated from the registry, and the Mind page keeps enough
    long-lived streams open that a fresh XHR can sit queued for ~25s — measured, not
    guessed. A launch row that takes half a minute to appear is a launch row nobody can
    use, so the list ships inside the HTML and the panel renders it synchronously;
    /api/engines stays as the fallback for anyone opening the file directly.
    """
    try:
        html = _INDEX.read_text(encoding="utf-8")
        tag = ("<script>window.__OMLI_ENGINES="
               + json.dumps(_engine_rows()) + ";</script>\n</head>")
        if "</head>" in html:
            return HTMLResponse(html.replace("</head>", tag, 1))
    except Exception:
        pass
    return FileResponse(_INDEX)


@app.get("/flowboard")
def flowboard() -> FileResponse:
    return FileResponse(_FLOWBOARD)


# --------------------------------------------------------------------------- #
# Notes tool (blg-55ad336ffd25) — capture surface over the note store + RAG.
# Root is overridable via OMLI_NOTES_ROOT so tests stay hermetic.
# --------------------------------------------------------------------------- #
def _notes_root():
    import os
    from pathlib import Path as _P
    r = os.environ.get("OMLI_NOTES_ROOT")
    return _P(r) if r else None


def _note_summary(n) -> dict:
    return {"id": n.id, "title": n.title, "kind": n.kind, "project": n.project,
            "updated": n.updated, "tags": list(n.tags),
            "sensitivity": (n.entity or {}).get("Sensitivity", "")}


@app.get("/notes")
def notes_page() -> FileResponse:
    return FileResponse(_NOTES_PAGE)


@app.get("/api/notes")
def api_notes_list() -> JSONResponse:
    from omli.notes.store import list_notes
    notes = sorted(list_notes(_notes_root()), key=lambda n: n.updated, reverse=True)
    return JSONResponse({"ok": True, "notes": [_note_summary(n) for n in notes]})


@app.get("/api/notes/templates")
def api_notes_templates() -> JSONResponse:
    from omli.notes.templates import template_names
    return JSONResponse({"ok": True, "templates": template_names()})


@app.get("/api/notes/daily")
def api_notes_daily() -> JSONResponse:
    from omli.notes.store import daily_note
    return JSONResponse({"ok": True, "note": daily_note(_notes_root()).to_dict()})


@app.get("/api/notes/search")
def api_notes_search(q: str = "", k: int = 8) -> JSONResponse:
    from omli.notes.search import search_notes
    if not q.strip():
        return JSONResponse({"ok": True, "hits": []})
    hits = search_notes(q, k=k, root=_notes_root())
    return JSONResponse({"ok": True, "hits": [h.to_dict() for h in hits]})


@app.get("/api/notes/proposals")
def api_notes_proposals() -> JSONResponse:
    """Watcher review queue (Notes N1). Text only — never image bytes."""
    from omli.notes.watcher import list_proposals
    items = []
    for p in list_proposals(_notes_root()):
        items.append({
            "id": p.id, "title": p.title, "distill": p.distill, "source": p.source,
            "captured_at": p.captured_at, "status": p.status,
            "screenshot_discarded": p.screenshot_discarded,
        })
    return JSONResponse({"ok": True, "proposals": items})


@app.post("/api/notes/proposals/{pid}/keep")
async def api_notes_proposal_keep(pid: str, request: Request) -> JSONResponse:
    """Human keep — the only durable act: mints a real note. Optional title/distill refine."""
    from omli.notes.watcher import keep_proposal
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    title = body.get("title")
    distill = body.get("distill")
    try:
        note = keep_proposal(
            pid, _notes_root(),
            title=str(title) if title is not None else None,
            distill=str(distill) if distill is not None else None,
            reindex=True)
    except LookupError:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "note_id": note.id, "note": note.to_dict()})


@app.post("/api/notes/proposals/{pid}/dismiss")
def api_notes_proposal_dismiss(pid: str) -> JSONResponse:
    from omli.notes.watcher import dismiss_proposal
    hit = dismiss_proposal(pid, _notes_root())
    if hit is None:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "id": hit.id, "status": hit.status})


@app.get("/api/notes/{note_id}")
def api_notes_get(note_id: str) -> JSONResponse:
    from omli.notes.atomic import lint_atomic
    from omli.notes.store import backlinks, load_note
    try:
        note = load_note(note_id, _notes_root())
    except (FileNotFoundError, ValueError):
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    back = [{"source": sid, "relation": l.relation} for sid, l in
            backlinks(note_id, _notes_root())]
    return JSONResponse({"ok": True, "note": note.to_dict(),
                         "backlinks": back, "atomicity": lint_atomic(note)})


@app.post("/api/notes")
async def api_notes_create(request: Request) -> JSONResponse:
    """Create a note through the store (distill field captured; entity-stamped)."""
    from omli.notes.atomic import lint_atomic
    from omli.notes.models import NoteLink
    from omli.notes.store import make_note, save_note
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    title = str((body or {}).get("title") or "").strip()
    if not title:
        return JSONResponse({"ok": False, "error": "title required"}, status_code=400)
    owner = getattr(getattr(request.state, "user", None), "username", "") or "unassigned"
    links = [NoteLink.from_dict(l) for l in (body.get("links") or []) if isinstance(l, dict)]
    note = make_note(
        title, body=str(body.get("body") or ""), distill=str(body.get("distill") or ""),
        cue=str(body.get("cue") or ""), project=str(body.get("project") or ""),
        kind=str(body.get("kind") or "note"), tags=list(body.get("tags") or []),
        links=links, owner=owner, sensitivity=str(body.get("sensitivity") or ""))
    save_note(note, _notes_root())
    from omli.notes.index import reindex           # semantic index (lexical reads files fresh)
    await asyncio.to_thread(reindex, note, _notes_root())
    return JSONResponse({"ok": True, "id": note.id, "note": note.to_dict(),
                         "atomicity": lint_atomic(note)})


@app.post("/api/notes/{note_id}")
async def api_notes_update(note_id: str, request: Request) -> JSONResponse:
    from omli.notes.store import update_note
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    allowed = {k: body[k] for k in ("title", "body", "distill", "cue", "project", "tags")
               if k in body}
    if "tags" in allowed:
        allowed["tags"] = tuple(str(t) for t in allowed["tags"])
    try:
        note = update_note(note_id, _notes_root(), **allowed)
    except (FileNotFoundError, ValueError):
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    from omli.notes.index import reindex
    await asyncio.to_thread(reindex, note, _notes_root())
    return JSONResponse({"ok": True, "note": note.to_dict()})


@app.get("/notes/outbox")
def notes_outbox_page() -> FileResponse:
    """The outbound-send review queue — pending comms sends + the append-only outbox ledger.
    Nothing leaves the hub without a human Approve here (Primitive 5)."""
    return FileResponse(_OUTBOX_PAGE)


@app.get("/api/notes/outbox/pending")
def api_outbox_pending() -> JSONResponse:
    """Queued sends awaiting a human decision (with the connection scope each will pass)."""
    from omli.notes.send import list_pending
    rows = list_pending(_notes_root())
    items = [{"ledger_id": r["ledger_id"], "ts": r.get("ts"), "note_id": r.get("note_id"),
              "target": r.get("target"), "target_kind": r.get("target_kind"),
              "floor": r.get("floor"), "route": r.get("route") or {},
              "title": (r.get("payload") or {}).get("title", "")}
             for r in rows]
    return JSONResponse({"ok": True, "count": len(items), "pending": items})


@app.get("/api/notes/outbox/ledger")
def api_outbox_ledger() -> JSONResponse:
    """The append-only outbox ledger — every attempt (sent / blocked / rejected / pending)."""
    from omli.notes.send import read_ledger
    rows = read_ledger(_notes_root())
    return JSONResponse({"ok": True, "count": len(rows), "ledger": list(reversed(rows))})


@app.post("/api/notes/outbox/approve")
async def api_outbox_approve(request: Request) -> JSONResponse:
    """Human approval of a queued connection-backed send: rebuild the transport from the stored
    route and fire it (still scope-gated + credential-resolved inside the transport). The acting
    human is stamped on the ledger row, so the send that left the hub names its approver."""
    from omli.notes.send import approve_pending_route
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    ledger_id = str((body or {}).get("ledger_id") or "").strip()
    if not ledger_id:
        return JSONResponse({"ok": False, "error": "ledger_id required"}, status_code=400)
    by = getattr(getattr(request.state, "user", None), "username", "") or ""
    try:
        res = await asyncio.to_thread(approve_pending_route, ledger_id, root=_notes_root(),
                                      by=by)
    except LookupError:
        return JSONResponse({"ok": False, "error": "no such pending send"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": res.ok, "status": res.status, "reason": res.reason,
                         "detail": res.detail})


@app.post("/api/notes/outbox/reject")
async def api_outbox_reject(request: Request) -> JSONResponse:
    """Human rejection of a queued send — an append-only ledger event; the note never leaves."""
    from omli.notes.send import reject_pending
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    ledger_id = str((body or {}).get("ledger_id") or "").strip()
    if not ledger_id:
        return JSONResponse({"ok": False, "error": "ledger_id required"}, status_code=400)
    by = getattr(getattr(request.state, "user", None), "username", "") or ""
    try:
        res = reject_pending(ledger_id, reason=str((body or {}).get("reason") or ""),
                             root=_notes_root(), by=by)
    except LookupError:
        return JSONResponse({"ok": False, "error": "no such pending send"}, status_code=404)
    return JSONResponse({"ok": True, "status": res.status, "reason": res.reason})


@app.get("/project")
def project_page() -> FileResponse:
    """The per-project drill-down page (opened by double-clicking a project node)."""
    return FileResponse(_PROJECT_PAGE)


@app.get("/component")
def component_page() -> FileResponse:
    """Full page for a core pipeline component (opened by double-clicking a satellite)."""
    return FileResponse(_COMPONENT_PAGE)


@app.get("/activity")
def activity_page() -> FileResponse:
    """Live-Ops board — the honest drill-down behind the Control Room's Working badge."""
    return FileResponse(_ACTIVITY_PAGE)


@app.get("/tree")
def tree_page() -> FileResponse:
    """Horizontally-scrolling repo forest — every scoped codebase as a live working-tree."""
    return FileResponse(_TREE_PAGE)


@app.get("/api/tree/forest")
def tree_forest(refresh: bool = False) -> JSONResponse:
    """The forest data: projects -> files -> functions/methods, ranked by hotness."""
    from omli.viz.forest import build_forest
    return JSONResponse(build_forest(use_cache=not refresh))


@app.get("/tree/project")
def tree_project_page() -> FileResponse:
    """One project's full directory tree — the drill-down behind a forest branch."""
    return FileResponse(_TREE_PROJECT_PAGE)


@app.get("/api/tree/project/{pid}")
def tree_project(pid: str, refresh: bool = False) -> JSONResponse:
    """Nested dir->file tree for one project, status per node (dirty/recency/hotness)."""
    from omli.viz.forest import build_project_tree
    return JSONResponse(build_project_tree(pid, use_cache=not refresh))


@app.get("/cicd")
def cicd_page() -> FileResponse:
    """The fleet CI/CD overview — one real pipeline graphic per registered project."""
    return FileResponse(_CICD_PAGE)


@app.get("/performance")
def performance_page() -> FileResponse:
    """Resource + throughput telemetry, broken out by OMLi's architecture."""
    return FileResponse(_PERFORMANCE_PAGE)


@app.get("/logs")
def logs_page() -> FileResponse:
    """Live + historical logging health: heartbeat, collection coverage, volumes."""
    return FileResponse(_LOGS_PAGE)


@app.get("/api/logs/status")
def logs_status() -> JSONResponse:
    """Live logging health — heartbeat freshness, per-source staleness, coverage audit."""
    from omli.logdb.collector import get_collector
    from omli.logdb.status import live_status
    var = _REPO / "var"
    payload = live_status(var, var / "logdb.sqlite")
    col = get_collector()
    payload["collector"] = None if col is None else {
        "interval_s": col.interval_s, "passes": col.passes,
        "records_added": col.records_added, "last_error": col.last_error,
        "chunks_embedded": col.chunks_embedded, "embed_error": col.embed_error,
        "backlog": col.backlog, "embedder": col.config.embedder_name,
    }
    return JSONResponse(payload)


@app.get("/api/logs/history")
def logs_history(hours: int = 48) -> JSONResponse:
    """Historical logging metrics — per-day/per-hour volumes, sources, pipeline state."""
    from omli.logdb.status import history
    var = _REPO / "var"
    return JSONResponse(history(var, var / "logdb.sqlite", hours=hours))


@app.get("/api/logs/source")
def logs_source(name: str) -> JSONResponse:
    """Drill-down for one source (or a transcripts/<slug>/* rollup): kinds, hourly
    volume, projects, latest samples, plus a request breakdown for runtime logs."""
    from omli.logdb.status import source_detail
    detail = source_detail(_REPO / "var" / "logdb.sqlite", name)
    return JSONResponse(detail, status_code=200 if detail.get("found") else 404)


@app.get("/api/logs/source/heartbeats")
def logs_source_heartbeats(name: str) -> JSONResponse:
    """Heartbeat deep-dive for one source: server sessions per pid, coverage gaps,
    and the load profile encoded in the 1 Hz beats."""
    from omli.logdb.status import heartbeat_detail
    detail = heartbeat_detail(_REPO / "var" / "logdb.sqlite", name)
    return JSONResponse(detail, status_code=200 if detail.get("found") else 404)


@app.get("/api/logs/source/path")
def logs_source_path(name: str, path: str) -> JSONResponse:
    """Request deep-dive for one path family inside one source: hourly latency
    trend and the slowest individual requests."""
    from omli.logdb.status import path_detail
    detail = path_detail(_REPO / "var" / "logdb.sqlite", name, path)
    return JSONResponse(detail, status_code=200 if detail.get("found") else 404)


@app.get("/api/cicd/fleet")
def cicd_fleet() -> JSONResponse:
    """Every registered project's real CI/CD pipeline, parsed from .github/workflows."""
    from omli.viz.project import fleet_cicd
    return JSONResponse({"projects": fleet_cicd()})


@app.get("/api/project/{project_id}")
def project_profile(project_id: str, refresh: bool = False) -> JSONResponse:
    prof = build_project_profile(project_id, refresh=refresh)
    if prof is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    return JSONResponse(prof)


@app.get("/api/project/{project_id}/handoff")
def project_handoff_seed(project_id: str) -> JSONResponse:
    """The full "pop out with context" seed — overview + active sprint + hub-context
    pointer, rendered by the one shared hand-off builder (omli.viz.task_prompt)."""
    prof = build_project_profile(project_id)
    if prof is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    from omli.viz.task_prompt import project_handoff
    return JSONResponse({"ok": True, "prompt": project_handoff(prof)})


@app.post("/api/project/{project_id}/ingest")
def project_ingest(project_id: str) -> JSONResponse:
    """Generate a profile for a registered-but-not-yet-ingested project.

    Writes the project's ``CanonicalInput`` root into the append-only artifact store —
    the same one-shot ``python -m omli.ingest`` performs fleet-wide, scoped to a single
    entry. That root is what makes ``build_family_metrics()`` (and therefore the profile)
    recognize the project. Idempotent: re-ingesting an already-rooted project is a no-op.

    Only names already listed in ``packs/projects.yaml`` can be ingested — the registry
    is human-owned DATA (Primitive 1); this never auto-registers an unknown project.
    """
    from omli.artifacts import ArtifactStore
    from omli.ingest import Ingestor, load_project_registry
    from omli.viz import topology

    registry = load_project_registry(_REPO / "packs" / "projects.yaml")
    entry = next((e for e in registry.entries if e.name == project_id), None)
    if entry is None:
        return JSONResponse(
            {"ok": False, "error": f"{project_id!r} is not in packs/projects.yaml — "
             "add it to the registry there first, then generate its profile."},
            status_code=404)
    if entry.skip:
        return JSONResponse(
            {"ok": False, "error": f"{project_id!r} is recorded but skipped"
             + (f": {entry.reason}" if entry.reason else "") + "."},
            status_code=409)

    store = ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")
    try:
        artifact = Ingestor(store, pack_name=registry.name,
                            pack_version=registry.version).ingest_entry(entry)
    except Exception as exc:  # a bad path/scan must never crash the page
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    # the family cache gates profile existence — rebuild it so the new root shows now
    topology.build_family_metrics(refresh=True)
    return JSONResponse({"ok": True, "project": project_id,
                         "ingested": artifact is not None})


@app.get("/api/project/{project_id}/conversations")
def project_conversations(project_id: str) -> JSONResponse:
    """Ranked cross-project conversation suggestions for this project (shared deps/stack)."""
    from omli.viz.affinity import conversation_suggestions
    if _project_dir(project_id) is None and build_project_profile(project_id) is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    return JSONResponse({"ok": True, "project": project_id,
                         "suggestions": conversation_suggestions(project_id)})


@app.post("/api/interact")
async def interact_projects(request: Request) -> JSONResponse:
    """Have OMLi's local model reason over a selected set of projects and propose how they
    should interact (shared components, data/APIs, transferable lessons, cross-project actions)."""
    from omli.viz.interact import interact
    try:
        body = await request.json()
    except Exception:
        body = {}
    projects = [str(p) for p in ((body or {}).get("projects") or [])][:8]
    return JSONResponse(interact(projects))


@app.post("/api/orchestrate/start")
def orchestrate_start() -> JSONResponse:
    """GO: sync all projects, then work them risk-first non-stop until done or stopped."""
    from omli.viz.orchestrator import start
    return JSONResponse(start())


@app.post("/api/orchestrate/stop")
def orchestrate_stop() -> JSONResponse:
    from omli.viz.orchestrator import stop
    return JSONResponse(stop())


@app.get("/api/orchestrate/status")
def orchestrate_status() -> JSONResponse:
    from omli.viz.orchestrator import status
    return JSONResponse(status())


@app.post("/api/project/{project_id}/read_code")
async def project_read_code(project_id: str, request: Request) -> JSONResponse:
    """Have OMLi's local model read the project's real source (optionally focused by query)."""
    from omli.viz.codereader import read_code
    try:
        body = await request.json()
    except Exception:
        body = {}
    query = str((body or {}).get("query", "") or "")[:300]
    path = _project_dir(project_id)
    if path is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    return JSONResponse(read_code(path, query))


@app.post("/api/project/{project_id}/workflow")
async def project_workflow(project_id: str, request: Request) -> JSONResponse:
    """Model-generated Mermaid schematic of the project: workflow, DoDAF SV-1, or SV-4."""
    from omli.viz.schematic import generate_schematic, resolve_view
    try:
        body = await request.json()
    except Exception:
        body = {}
    view = resolve_view((body or {}).get("view"))
    path = _project_dir(project_id)
    if path is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    return JSONResponse(generate_schematic(path, view))


@app.post("/api/project/{project_id}/suggest_ai")
def project_suggest_ai(project_id: str) -> JSONResponse:
    """RAG refinement: ground a local model on the project's plan + context, return steps."""
    from omli.models.ollama import OllamaModel
    from omli.models.registry import load_registry
    from omli.viz.suggest import assemble_context

    prof = build_project_profile(project_id)
    if prof is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)

    # Resolve a local model from the registry (HARD CONSTRAINT #1: never named in code here).
    try:
        reg = load_registry(_REPO / "packs" / "backlog" / "registry.yaml")
        entry = next((e for e in reg if e.adapter == "ollama"), None)
    except Exception:
        entry = None
    if entry is None:
        return JSONResponse({"ok": False, "error": "no local model registered"}, status_code=503)

    prompt = (
        "You are a delivery lead. Using ONLY the project state below, propose the 3 most "
        "valuable next steps. Be concrete and ground each step in a specific sprint, "
        "blocked item, or commit. Number them.\n\n" + assemble_context(prof)
    )
    try:
        text = OllamaModel(model=entry.serving_tag, host=entry.endpoint,
                           timeout_s=180).generate(prompt)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"local model unavailable: {exc}"},
                            status_code=502)
    return JSONResponse({"ok": True, "model": entry.serving_tag, "text": text.strip()})


@app.post("/api/project/{project_id}/generate_context")
def project_generate_context(project_id: str) -> JSONResponse:
    """Regenerate this project's hub-managed context overlay from OMLi's own knowledge.

    Writes context/projects/<id>.md from the project's ingested CanonicalInput + latest
    assessment + roadmap, then returns the refreshed compose() context (base + overlay)
    so the page can re-render the "Context fed by the hub" panel with both parts.
    """
    from omli.artifacts import ArtifactStore
    from omli.context.generate import NoInputError, generate_overlay
    from omli.viz.project import _context_view

    store = ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")
    try:
        res = generate_overlay(project_id, store, _REPO)
    except NoInputError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except Exception as exc:  # never let a regenerate crash the page
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    path = _project_dir(project_id)
    context = _context_view(project_id, str(path) if path else None)
    return JSONResponse({"ok": True, "overlay_path": str(res.path),
                         "has_assessment": res.has_assessment,
                         "completion": res.completion, "context": context})


@app.get("/context")
def context_cockpit_page() -> FileResponse:
    """The Context Cockpit — read-only dashboard of how context is managed (history + now)."""
    return FileResponse(_CONTEXT_PAGE)


@app.get("/api/context/cockpit")
def context_cockpit_data() -> JSONResponse:
    """Three-panel context dashboard payload: sync health, token budget, operating model."""
    from omli.viz.context_cockpit import build_cockpit
    return JSONResponse(build_cockpit())


@app.get("/api/context/projects")
def context_projects() -> JSONResponse:
    """Projects whose hub context can be refreshed (i.e. have an ingested CanonicalInput)."""
    from omli.artifacts import ArtifactStore
    from omli.context.generate import ingested_projects
    store = ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")
    return JSONResponse({"projects": list(ingested_projects(store))})


@app.get("/api/context/library")
def context_library() -> JSONResponse:
    """List every hub-composed context document available to open from the floor."""
    from omli.context.library import list_documents
    return JSONResponse({"documents": [e.to_dict() for e in list_documents()]})


@app.get("/api/context/library/{doc_id}")
def context_library_document(doc_id: str) -> JSONResponse:
    """Open one hub-composed context document full-text (base + that project's overlay)."""
    from omli.context.library import DocumentNotFound, read_document
    try:
        composed = read_document(doc_id)
    except DocumentNotFound:
        return JSONResponse({"ok": False, "error": f"no context document {doc_id!r}"},
                            status_code=404)
    return JSONResponse({"ok": True, "id": composed.project, "version": composed.version,
                         "parts": list(composed.parts), "body": composed.payload})


def context_refresh_targets(body: dict) -> list[str]:
    """Project ids a refresh request will visit. ``all`` = every registered project."""
    if bool((body or {}).get("all")):
        return list(_registered_projects())
    seen: set[str] = set()
    projects: list[str] = []
    for p in ((body or {}).get("projects") or []):
        pid = str(p).strip()
        if pid and pid not in seen:
            seen.add(pid)
            projects.append(pid)
    return projects


@app.post("/api/context/refresh")
async def context_refresh(request: Request) -> JSONResponse:
    """Regenerate hub context overlays for selected projects, or ``all`` of them.

    Body: ``{"projects": ["project-a", "project-b"]}`` or ``{"all": true}``. Each project is
    regenerated independently; one that has never been ingested is reported as skipped
    rather than failing the whole batch.
    """
    from omli.artifacts import ArtifactStore
    from omli.context.generate import NoInputError, generate_overlay
    try:
        body = await request.json()
    except Exception:
        body = {}
    store = ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")
    projects = context_refresh_targets(body or {})
    if not projects:
        return JSONResponse({"ok": False, "error": "no projects selected"}, status_code=400)

    results, refreshed, skipped = [], 0, 0
    for pid in projects:
        try:
            res = generate_overlay(pid, store, _REPO)
            results.append({"project": pid, "ok": True, "overlay_path": str(res.path),
                            "completion": res.completion, "has_assessment": res.has_assessment})
            refreshed += 1
        except NoInputError as exc:
            results.append({"project": pid, "ok": False, "error": str(exc)})
            skipped += 1
        except Exception as exc:  # one bad project must not sink the batch
            results.append({"project": pid, "ok": False, "error": str(exc)})
            skipped += 1
    _append_activity({"project": "omli", "action": "context_refresh", "status": "done",
                      "detail": f"{refreshed} refreshed, {skipped} skipped"})
    return JSONResponse({"ok": True, "refreshed": refreshed, "skipped": skipped,
                         "count": len(projects), "results": results})


def context_refresh_progress(index: int, total: int, project: str) -> dict:
    """0..1 fraction for a long-op progress bar. ``total==0`` reports 1.0."""
    n = int(total or 0)
    i = max(0, int(index))
    frac = 1.0 if n <= 0 else min(1.0, (i + 1) / n)
    return {"fraction": frac, "project": project, "index": i, "total": n}


@app.get("/api/context/refresh/stream")
async def context_refresh_stream(request: Request) -> StreamingResponse:
    """SSE of context-refresh progress (FLOOR F3). Emits ``progress`` with a 0..1
    ``fraction`` as each registered project is visited, then ``end``.
    """
    from omli.artifacts import ArtifactStore
    from omli.context.generate import NoInputError, generate_overlay

    projects = list(_registered_projects())
    store = ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")

    async def gen():
        _sse_conn_delta(1)
        try:
            n = len(projects)
            yield _sse("progress", context_refresh_progress(-1, n, ""))
            results, refreshed, skipped = [], 0, 0
            for i, pid in enumerate(projects):
                if await request.is_disconnected():
                    break
                try:
                    res = generate_overlay(pid, store, _REPO)
                    results.append({"project": pid, "ok": True,
                                    "overlay_path": str(res.path),
                                    "completion": res.completion})
                    refreshed += 1
                except NoInputError as exc:
                    results.append({"project": pid, "ok": False, "error": str(exc)})
                    skipped += 1
                except Exception as exc:
                    results.append({"project": pid, "ok": False, "error": str(exc)})
                    skipped += 1
                yield _sse("progress", context_refresh_progress(i, n, pid))
            yield _sse("end", {"ok": True, "fraction": 1.0,
                               "refreshed": refreshed, "skipped": skipped,
                               "count": len(projects), "results": results})
        finally:
            _sse_conn_delta(-1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/project/{project_id}/task/status")
async def project_task_status(project_id: str, request: Request) -> JSONResponse:
    """Set a roadmap requirement's status (hub-owned YAML roadmaps only)."""
    from omli.viz.roadmap import set_requirement_status
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    sprint = str((body or {}).get("sprint", "")).strip()
    title = str((body or {}).get("title", "")).strip()
    status = str((body or {}).get("status", "")).strip()
    if not (sprint and title and status):
        return JSONResponse({"ok": False, "error": "sprint, title, status required"},
                            status_code=400)
    changed = set_requirement_status(project_id, sprint, title, status)
    return JSONResponse({"ok": True, "changed": changed})


@app.post("/api/project/{project_id}/task/launch")
async def project_task_launch(project_id: str, request: Request) -> JSONResponse:
    """Open a local Claude terminal in the project's dir, scoped to one roadmap task."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    sprint = str((body or {}).get("sprint", "")).strip()
    title = str((body or {}).get("title", "")).strip()
    if not title:
        return JSONResponse({"ok": False, "error": "title required"}, status_code=400)
    path = None
    for fam in build_family_metrics():
        if fam.get("id") == project_id:
            path = fam.get("path")
            break
    prompt = (f'Work on this roadmap task for the "{project_id}" project.\n\n'
              f'Task: {title}\nSprint: {sprint}\n\n'
              f"It's tracked in the OMLi plan-of-record. Read CLAUDE.md first, implement it "
              f"following the project's conventions, then the roadmap item can be marked done.")
    ok = _open_claude_terminal(Path(path) if path else _REPO, prompt)
    return JSONResponse({"ok": ok, "prompt": prompt})


@app.post("/api/project/{project_id}/sync")
def project_sync(project_id: str) -> JSONResponse:
    """Pull the hub's composed context into the project's working copy (.aimli/)."""
    from omli.context.sync import load_registry, resolve_entry, sync_entry
    try:
        entry = resolve_entry(load_registry(), name=project_id)
    except LookupError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    try:
        res = sync_entry(entry)
    except Exception as exc:  # surface a path/permission failure to the UI
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "changed": res.changed, "version": res.version,
                         "path": str(res.path), "parts": list(res.parts)})


# Deterministic post-gate on the recommend-steps model call (Primitive 2). A reply line
# only becomes a candidate task title if it is title-shaped; prose openers, headings
# ("...:"), and over-length sentences are REJECTED, never trimmed — a truncated sentence
# is not a task. (2026-07-08 incident: a prose summary reply was line-split and truncated
# into six roadmap "requirements".)
_STEP_MAX_LEN = 140
_STEP_PROSE_STARTS = (
    "here are", "here's", "next steps", "sprint", "these ", "this ", "that ",
    "it ", "it's", "its ", "the ", "there ", "those ", "in summary", "overall",
    "based on", "note:", "completed", "as an ai",
)


def _normalize_step_line(s: str) -> str:
    """Peel leading list markers and surrounding markdown emphasis so the title-shape
    gate judges the underlying text — and so a kept title lands clean.

    Without this a bold heading like '**Loops:**' loses only its first '*' to the
    single-marker bullet strip and survives as '*Loops:**'; the trailing '**' then hides
    the ':' from the heading check, so the fragment passes. (2026-07-16 incident: a
    recommend_steps reply structured as '**Loops:** / Loop 1: … / **Gates:**' leaked the
    two heading fragments into 'Auto sprint (4)'.)"""
    import re as _re
    prev = None
    s = str(s).strip()
    while s != prev:                       # peel repeatedly: '- **Loops:**' -> 'Loops:'
        prev = s
        s = _re.sub(r"^(\d+[.)]\s*|[-*•▪+]\s*)", "", s).strip()   # leading list marker
        s = s.strip("*_`~ ").strip()                             # surrounding emphasis
    return s


def _step_title_ok(s: str) -> bool:
    """True iff a line is shaped like a short imperative task title."""
    s = _normalize_step_line(s)
    if len(s) < 3 or len(s) > _STEP_MAX_LEN or s.endswith(":"):
        return False
    return not s.lower().startswith(_STEP_PROSE_STARTS)


def _gate_step_titles(steps) -> list:
    """The per-title gate applied wherever steps approach the plan-of-record."""
    out = [_normalize_step_line(s) for s in (steps or []) if str(s).strip()]
    return [s for s in out if s and _step_title_ok(s)][:12]


def _parse_steps(text: str, cap: int = 6) -> list:
    """Split a model reply into clean step titles (strip numbering/bullets/prose).

    Whole-reply gate: when rejected lines are at least as numerous as kept ones, the
    reply is prose that flunked the format contract — return NO steps rather than let
    summary fragments through (the surviving fragments of a summary are still not tasks).
    """
    kept: list = []
    rejected = 0
    for ln in (text or "").splitlines():
        s = _normalize_step_line(ln)
        if not s:
            continue
        if not _step_title_ok(s):
            rejected += 1
            continue
        kept.append(s)
        if len(kept) >= cap:
            break
    return [] if rejected >= len(kept) else kept


# Deterministic restatement gate (Primitive 2). Auto sprint (5) was the third
# recommend-steps incident: the model returned already-done intake titles as a
# "next" sprint (SCQC / assistant / emergence / recall / branding). Title-shape
# and markdown-heading gates (2026-07-08, 2026-07-16) do not catch a well-formed
# restatement of work that is already on the plan-of-record.
_TITLE_STOPWORDS = frozenset({
    "a", "an", "the", "of", "on", "in", "at", "to", "for", "and", "or", "with",
    "from", "by", "as", "is", "be", "should", "need", "might", "want", "like",
    "when", "i", "id", "my", "our", "its",
})


def _title_tokens(s: str) -> tuple[str, ...]:
    import re as _re
    words = _re.findall(r"[a-z0-9]+", str(s).lower())
    return tuple(w for w in words if w not in _TITLE_STOPWORDS and len(w) > 1)


def _token_eq(a: str, b: str) -> bool:
    if a == b:
        return True
    # Prefix match catches warehouse/warehous, visualize/visualization.
    return min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a))


def titles_restate(new: str, existing: str) -> bool:
    """True when `new` is the same task as `existing` under token coverage.

    Single leftover words ('Assistant') are not a restatement — too generic.
    A short title whose tokens are almost all already on a longer existing
    title (or the reverse) is.
    """
    a, b = _title_tokens(new), _title_tokens(existing)
    if not a or not b:
        return False
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) < 2:
        return False
    used = [False] * len(longer)
    matched = 0
    for token in shorter:
        for i, other in enumerate(longer):
            if not used[i] and _token_eq(token, other):
                used[i] = True
                matched += 1
                break
    return matched / len(shorter) >= 0.75


def _drop_restated_titles(steps, existing_titles) -> list:
    """Keep only titles that do not restate something already on the roadmap."""
    existing = [str(t).strip() for t in (existing_titles or []) if str(t).strip()]
    kept: list = []
    for step in steps or []:
        text = str(step).strip()
        if not text:
            continue
        if any(titles_restate(text, prior) for prior in existing):
            continue
        kept.append(text)
    return kept


@app.post("/api/project/{project_id}/recommend_steps")
def project_recommend_steps(project_id: str) -> JSONResponse:
    """Have a local model recommend concrete next-step task titles for the next sprint."""
    from omli.models.ollama import OllamaModel
    from omli.models.registry import load_registry
    from omli.viz.suggest import assemble_context
    prof = build_project_profile(project_id)
    if prof is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"}, status_code=404)
    try:
        reg = load_registry(_REPO / "packs" / "backlog" / "registry.yaml")
        entry = next((e for e in reg if e.adapter == "ollama"), None)
    except Exception:
        entry = None
    if entry is None:
        return JSONResponse({"ok": False, "error": "no local model registered"}, status_code=503)
    prompt = (
        "You are a delivery lead planning the NEXT sprint. Using ONLY the project state below, "
        "propose 3-5 concrete, actionable next steps for that sprint. Output ONE step per line "
        "as a short imperative task title (e.g. 'Add CLI entrypoint'). No numbering, no prose, "
        "no headings. Do not restate work already listed as done or already on the roadmap.\n\n"
        + assemble_context(prof))
    try:
        text = OllamaModel(model=entry.serving_tag, host=entry.endpoint, timeout_s=180).generate(prompt)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"local model unavailable: {exc}"}, status_code=502)
    from omli.viz.roadmap import requirement_titles
    steps = _drop_restated_titles(_parse_steps(text), requirement_titles(project_id, hub=_REPO))
    return JSONResponse({"ok": True, "model": entry.serving_tag,
                         "steps": steps, "text": text.strip()})


@app.post("/api/project/{project_id}/build_sprint")
async def project_build_sprint(project_id: str, request: Request) -> JSONResponse:
    """Persist a new sprint (from recommended steps) into the hub-owned roadmap YAML."""
    from omli.viz.roadmap import add_sprint
    try:
        body = await request.json()
    except Exception:
        body = {}
    posted = [str(s).strip() for s in ((body or {}).get("steps") or []) if str(s).strip()]
    steps = _gate_step_titles(posted)
    name = str((body or {}).get("name") or "").strip() or "Next sprint"
    goal = str((body or {}).get("goal") or "").strip()
    if not posted:
        return JSONResponse({"ok": False, "error": "no steps to build a sprint from"}, status_code=400)
    # The same deterministic gate guards the persistence boundary (Primitive 2): steps
    # originate from a model reply, so prose fragments must not enter the plan-of-record
    # even when posted back by a client. Mostly-prose payloads are rejected outright.
    if not steps or len(posted) - len(steps) >= len(steps):
        return JSONResponse(
            {"ok": False, "dropped": [s for s in posted if s not in steps],
             "error": "steps failed the title gate (model prose is not a plan) — "
                      "re-recommend or edit the steps into short task titles"},
            status_code=400)
    if build_project_profile(project_id) is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"}, status_code=404)
    # Already-on-the-plan restatements (Auto sprint 5): a well-formed title that
    # restates an existing requirement is not new work. All-restatement payloads
    # are rejected outright so they cannot land as another empty sprint.
    from omli.viz.roadmap import requirement_titles
    fresh = _drop_restated_titles(steps, requirement_titles(project_id, hub=_REPO))
    if not fresh:
        return JSONResponse(
            {"ok": False, "dropped": steps,
             "error": "steps restate requirements already on this project's roadmap — "
                      "re-recommend genuinely new work"},
            status_code=400)
    sprint = add_sprint(project_id, name, fresh, goal=goal, hub=_REPO)
    return JSONResponse({"ok": True, "sprint": sprint})


@app.post("/api/project/{project_id}/run_sprint")
async def project_run_sprint(project_id: str, request: Request) -> JSONResponse:
    """Launch a local Claude terminal in the project dir to work a whole sprint's open tasks."""
    from omli.viz.roadmap import load_roadmap
    try:
        body = await request.json()
    except Exception:
        body = {}
    name = str((body or {}).get("name") or "").strip()
    path = None
    for fam in build_family_metrics():
        if fam.get("id") == project_id:
            path = fam.get("path")
            break
    rm = load_roadmap(project_id, path, _REPO)
    sprint = next((s for s in rm.get("sprints", []) if s.get("name") == name), None)
    if sprint is None:
        return JSONResponse({"ok": False, "error": f"sprint {name!r} not found"}, status_code=404)
    todo = [r["title"] for r in sprint["requirements"] if r["status"] != "done"]
    if not todo:
        return JSONResponse({"ok": False, "error": "sprint has no open tasks"}, status_code=400)
    tasks = "\n".join(f"  {i + 1}. {t}" for i, t in enumerate(todo))
    prompt = (f'Work the "{name}" sprint for the "{project_id}" project.\n\n'
              f'Goal: {sprint.get("goal") or name}\n\nTasks:\n{tasks}\n\n'
              "Read CLAUDE.md first. Implement each task following the project's conventions, "
              "committing as you go; each maps to a requirement in the OMLi plan-of-record.")
    ok = _open_claude_terminal(Path(path) if path else _REPO, prompt)
    return JSONResponse({"ok": ok, "prompt": prompt, "tasks": todo, "sprint": name})


@app.post("/api/project/{project_id}/start_step")
async def project_start_step(project_id: str, request: Request) -> JSONResponse:
    """Start ONE suggested step right now: open a seeded Claude terminal in the project dir.

    The one-click counterpart to "➕ Up next" — no pooling round-trip. A sprint/milestone card
    still materialises its sprint first (same append-only path as working it from the pool), so
    Start is consistent with the Up-Next runner; a concrete task gets the standard task prompt.
    """
    from omli.viz.sprintlink import (is_sprint_card, materialize_sprint_for_card,
                                     sprint_handoff_prompt)
    try:
        body = await request.json()
    except Exception:
        body = {}
    title = str((body or {}).get("title") or "").strip()
    if not title:
        return JSONResponse({"ok": False, "error": "title required"}, status_code=400)
    if build_project_profile(project_id) is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"}, status_code=404)
    card = {"project": project_id, "title": title,
            "why": str((body or {}).get("why") or ""),
            "ref": (body or {}).get("ref"), "tag": str((body or {}).get("tag") or "")}
    autorun = str((body or {}).get("autorun") or request.query_params.get("autorun") or "")
    if autorun not in ("1", "true", "yes"):
        try:
            from omli.viz import decisions as _dec
            n_pending = len(_dec.pending(_decisions_store()))
        except Exception:
            n_pending = 0
        if n_pending:
            return JSONResponse(
                {"ok": False, "error": f"{n_pending} pending human decisions — "
                 "approve or reject at /decisions, or retry with autorun=1",
                 "pending": n_pending},
                status_code=409,
            )
    cwd = _project_dir(project_id) or _REPO
    if is_sprint_card(card):
        info = materialize_sprint_for_card(card, project=project_id, proj_dir=str(cwd), hub=_REPO)
        prompt = sprint_handoff_prompt(project_id, info["sprint"], info["open_tasks"], goal=info["goal"])
    else:
        prompt = _pool_prompt(card)
    from omli.viz import sessions as _sess
    mode = str((_sess.get_work_mode() or {}).get("mode") or "terminal")
    if mode == "background":
        from omli.viz.pool import add as pool_add
        item = pool_add(card)
        return JSONResponse({"ok": True, "mode": "background", "queued": item.get("id"),
                             "prompt": prompt})
    ok = _open_claude_terminal(Path(cwd), prompt)
    return JSONResponse({"ok": ok, "mode": "terminal", "prompt": prompt})


@app.post("/api/project/{project_id}/reassess")
def project_reassess(project_id: str) -> JSONResponse:
    """Re-run just this project through OMLi's assessment chain (Spec→…→Outcome, forced)."""
    from omli.backlog.processor import DEFAULT_STORE, process_backlog
    from omli.models.provider import default_provider_table
    from omli.models.registry import load_registry
    from omli.viz.orchestrator import _packs
    if build_project_profile(project_id) is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"}, status_code=404)
    try:
        registry = load_registry(_REPO / "packs" / "backlog" / "registry.yaml")
        store = str(_REPO / DEFAULT_STORE)
        res = process_backlog(store, registry, _packs(), default_provider_table(),
                              projects=[project_id], force=True)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"reassess failed: {exc}"}, status_code=502)
    r = res[0] if res else {"project": project_id, "status": "no-op"}
    return JSONResponse({"ok": True, "status": r.get("status"),
                         "assessment": r.get("assessment", ""), "result": r})


def _download(built: tuple[str, str] | None, project_id: str) -> PlainTextResponse | JSONResponse:
    if built is None:
        return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                            status_code=404)
    filename, text = built
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/project/{project_id}/export/context", response_model=None)
def project_export_context(project_id: str) -> PlainTextResponse | JSONResponse:
    """Download the composed hub context this project receives, as Markdown."""
    return _download(build_context_export(project_id), project_id)


@app.get("/api/project/{project_id}/export/specs", response_model=None)
def project_export_specs(project_id: str) -> PlainTextResponse | JSONResponse:
    """Download the project's plan-of-record + dependency manifests, as Markdown."""
    return _download(build_specs_export(project_id), project_id)


@app.get("/new")
def new_page() -> FileResponse:
    """The project creation center (5 base questions + model-guided 10-Q interview)."""
    return FileResponse(_NEW_PAGE)


def _genesis_base(body: dict) -> dict:
    """Normalize an intake body into a base dict carrying a derived id + model choice."""
    from omli.genesis import choose_model, derive_id
    base = dict((body or {}).get("base") or body or {})
    base["id"] = derive_id(str(base.get("name", "") or base.get("id", "")))
    choice = choose_model(base)
    base["model"] = {"model_id": choice.model_id, "adapter": choice.adapter,
                     "escalated": choice.escalated, "reason": choice.reason,
                     "available": choice.available}
    return base


@app.get("/api/new/config")
def new_config() -> JSONResponse:
    """The 5 base questions + the 6 archetypes the wizard renders."""
    from omli.genesis.questions import ARCHETYPES, BASE_QUESTIONS, INTERVIEW_TOTAL
    return JSONResponse({"questions": BASE_QUESTIONS, "archetypes": ARCHETYPES,
                         "interview_total": INTERVIEW_TOTAL})


@app.post("/api/new/model")
async def new_model(request: Request) -> JSONResponse:
    """Given the 5 base answers, report which model OMLi chose (and why)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    base = _genesis_base(body)
    return JSONResponse({"ok": True, "id": base["id"], "model": base["model"]})


@app.post("/api/new/interview")
async def new_interview(request: Request) -> JSONResponse:
    """Return the next adaptive interview question, given answers so far."""
    from omli.genesis import choose_model, get_generate, next_question
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    base = _genesis_base(body)
    answers = list((body or {}).get("answers") or [])
    generate = get_generate(choose_model(base))
    q = next_question(base, answers, generate=generate)
    return JSONResponse({"ok": True, "id": base["id"], "model": base["model"], **q})


@app.post("/api/new/synthesize")
async def new_synthesize(request: Request) -> JSONResponse:
    """Synthesize the full genesis bundle from the base answers + interview transcript."""
    from omli.genesis import choose_model, get_generate, synthesize
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    base = _genesis_base(body)
    qa = list((body or {}).get("qa") or [])
    generate = get_generate(choose_model(base))
    bundle = synthesize(base, qa, generate=generate)
    return JSONResponse({"ok": True, "bundle": bundle.to_view()})


@app.post("/api/new/create")
async def new_create(request: Request) -> JSONResponse:
    """Write the approved (possibly edited) bundle into the hub, registry, and project dir."""
    from omli.genesis import write_bundle
    from omli.genesis.write import GenesisError
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    payload = (body or {}).get("bundle") or body
    try:
        result = write_bundle(payload)
    except GenesisError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"write failed: {exc}"}, status_code=500)
    # Bust the process-cached family/health metrics so the new project resolves on the
    # project page and floor immediately (the registry file just changed under them).
    try:
        from omli.viz.topology import build_family_metrics
        build_family_metrics(refresh=True)
    except Exception:
        pass
    return JSONResponse(result.to_dict())


@app.get("/connections")
def connections_page() -> FileResponse:
    """Guided authoring surface for the Connection Registry (default-deny, draft-only)."""
    return FileResponse(_CONNECTIONS_PAGE)


@app.get("/api/connections/template")
def connections_template() -> JSONResponse:
    """A valid starting registry (the shipped example) for the wizard to pre-fill."""
    from omli.connections import authoring
    return JSONResponse({"ok": True, "registry": authoring.template()})


@app.post("/api/connections/validate")
async def connections_validate(request: Request) -> JSONResponse:
    """Run the canonical Python validator over an assembled registry."""
    from omli.connections import authoring
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "errors": ["invalid json"]}, status_code=400)
    registry = (body or {}).get("registry") or body
    return JSONResponse(authoring.validate(registry))


@app.post("/api/connections/dryrun")
async def connections_dryrun(request: Request) -> JSONResponse:
    """Dry-run the real scope gate over config-derived sample actions."""
    from omli.connections import authoring
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "errors": ["invalid json"]}, status_code=400)
    registry = (body or {}).get("registry") or body
    connection_id = (body or {}).get("connection_id")
    return JSONResponse(authoring.dry_run(registry, connection_id))


@app.post("/api/connections/yaml")
async def connections_yaml(request: Request) -> JSONResponse:
    """Render the assembled registry as canonical (server-side) YAML for the review step."""
    from omli.connections import authoring
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "errors": ["invalid json"]}, status_code=400)
    registry = (body or {}).get("registry") or body
    return JSONResponse({"ok": True, "yaml": authoring.to_yaml(registry)})


@app.get("/compost")
def compost_page() -> FileResponse:
    """Compost: decompose a coarse roadmap into DoD-grade requirements (propose-only)."""
    return FileResponse(_COMPOST_PAGE)


@app.get("/api/compost/projects")
def compost_projects() -> JSONResponse:
    """Registry projects graded for decomposability (deterministic, no model)."""
    from omli.viz.compost import list_projects
    return JSONResponse({"ok": True, "projects": list_projects()})


@app.post("/api/compost/understand")
async def compost_understand(request: Request) -> JSONResponse:
    """Deterministic understanding of one project — the material the human
    picks particulars from. No model call happens here (Primitive 2: an LLM
    is never the first decision-maker)."""
    from omli.viz.compost import understand
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    project = str((body or {}).get("project", "")).strip()
    if not project:
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    try:
        return JSONResponse({"ok": True, **understand(project)})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            status_code=502)


@app.post("/api/compost/run")
async def compost_run(request: Request) -> JSONResponse:
    """One gated decomposition run. Writes a program-named proposal only —
    never the plan-of-record; promotion stays human."""
    from omli.viz.compost import run
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    project = str((body or {}).get("project", "")).strip()
    if not project:
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    try:
        # to_thread: a decomposition run drives an engine (model calls) and blocks.
        result = await asyncio.to_thread(
            run,
            project,
            slug=str(body.get("slug", "") or "compost"),
            engine=str(body.get("engine", "auto")),
            focus_sprints=body.get("sprints") or None,
            max_reqs=body.get("max_reqs"),
            guidance=str(body.get("guidance", "") or ""),
        )
        return JSONResponse(result)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            status_code=502)


@app.post("/api/connections/draft")
async def connections_draft(request: Request) -> JSONResponse:
    """Write a status:draft registry to the gitignored drafts dir. Never production, never a PR."""
    from omli.connections import authoring
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "errors": ["invalid json"]}, status_code=400)
    registry = (body or {}).get("registry") or body
    result = authoring.save_draft(registry)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.get("/mindmap")
def mindmap_page() -> FileResponse:
    """The ideation canvas (RAG + Ollama mind map)."""
    return FileResponse(_MINDMAP_PAGE)


@app.get("/roadmap")
def roadmap_page() -> FileResponse:
    """The roadmap creator (horizontal tree over the mindmap store + brain)."""
    return FileResponse(_ROADMAP_PAGE)


# --- OMLion: the companion console -------------------------------------------------

@app.get("/omlion")
def omlion_page() -> FileResponse:
    """OMLion — the hub's companion: live state, transcript, and a command line."""
    return FileResponse(_OMLION_PAGE)


@app.get("/api/omlion/state")
def omlion_state() -> JSONResponse:
    from omli.viz.omlion import build_state
    return JSONResponse(build_state())


@app.post("/api/omlion/command")
async def omlion_command(request: Request) -> JSONResponse:
    """One command: read queries answered deterministically, actions PROPOSED
    (never run — see /api/omlion/act), anything else = one local-model call
    grounded on the live snapshot, offline fallback. Never stalls."""
    from omli.viz.omlion import handle_command
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    text = str((body or {}).get("text", "")).strip()
    try:
        result = handle_command(text)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **result})


@app.post("/api/omlion/act")
async def omlion_act(request: Request) -> JSONResponse:
    """Execute one HUMAN-CONFIRMED action from the whitelist. The confirm chip on
    the page is the approval gate; every execution is appended to the audit log."""
    from omli.viz.omlion import execute_action
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    action_id = str((body or {}).get("id", "")).strip()
    if not action_id:
        return JSONResponse({"ok": False, "error": "action id required"}, status_code=400)
    user = getattr(request.state, "user", None)
    actor = user.username if user else "anonymous"
    try:
        result = execute_action(action_id, (body or {}).get("args") or {}, actor=actor)
    except Exception as exc:
        return JSONResponse({"ok": False, "detail": f"action failed: {exc}"},
                            status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


# --- Rigor Rail: the locked, gated DS-methodology walkthrough ----------------------

@app.get("/rigor_rail")
def rigor_rail_page() -> FileResponse:
    """The Rigor Rail — a locked, stage-by-stage guided walkthrough that drives the S2
    Rail engine, enforces the S1 gates, and presents the append-only artifact chain."""
    return FileResponse(_RIGOR_RAIL_PAGE)


@app.get("/api/rail/state")
def rail_state() -> JSONResponse:
    """One snapshot: stages (done/current/locked), the current stage's enforced rule(s) +
    playbook depth, the accumulated analysis-state, and the artifact chain so far."""
    from omli.viz.rigor_rail import build_state
    return JSONResponse(build_state())


@app.post("/api/rail/act")
async def rail_act(request: Request) -> JSONResponse:
    """Gate the current stage's facts through the Rail engine. On a violation the block +
    messages are surfaced and the walk does NOT advance; on a pass a successor is written
    and the walk advances. `{"reset": true}` starts a fresh walk."""
    from omli.viz.rigor_rail import advance
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}
    stage = str(body.get("stage", "")).strip()
    facts = body.get("facts") or {}
    reset = bool(body.get("reset"))
    if not isinstance(facts, dict):
        return JSONResponse({"ok": False, "error": "facts must be an object"}, status_code=400)
    try:
        result = advance(stage=stage, facts=facts, reset=reset)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.get("/api/mindmap/list")
def mindmap_list(request: Request) -> JSONResponse:
    from omli.mindmap.store import list_maps
    q = str(request.query_params.get("q") or "")
    tag = str(request.query_params.get("tag") or "")
    project = str(request.query_params.get("project") or "")
    return JSONResponse({"maps": list_maps(q=q, tag=tag, project=project)})


@app.get("/api/mindmap/tag-suggestions")
def mindmap_tag_suggestions() -> JSONResponse:
    """Known context projects + bridge apps for node-tag autocomplete.

    Defined before the /{map_id} route so the literal path wins over the path param."""
    from omli.mindmap.tags import tag_vocabulary
    return JSONResponse({"ok": True, **tag_vocabulary(_REPO)})


@app.get("/api/mindmap/projects")
def mindmap_projects() -> JSONResponse:
    """The honeycomb palette: projects OMLi has scoped, with icons + capabilities.

    Declared before /{map_id} so the literal path wins over the path param."""
    from omli.mindmap.projects import list_projects
    return JSONResponse({"ok": True, "projects": list_projects(_REPO)})


@app.get("/api/mindmap/{map_id}")
def mindmap_get(map_id: str) -> JSONResponse:
    from omli.dump.redact import redact_board
    from omli.mindmap.events import EditStore
    from omli.mindmap.models import RELATION_GLOSS
    from omli.mindmap.store import load_map
    try:
        graph = load_map(map_id)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    # Serialization-time redaction only — the snapshot under var/mindmaps/ is
    # never rewritten. "relations" and "attribution" are additive keys (mini-card
    # P0); attribution reuses the same append-only fold the standalone
    # /attribution endpoint serves, keyed by node id.
    return JSONResponse({
        "ok": True,
        "map": redact_board(graph.to_dict()),
        "relations": dict(RELATION_GLOSS),
        "attribution": EditStore().summary_for_map(map_id)["nodes"],
    })


@app.get("/api/mindmap/dump/config")
def mindmap_dump_config() -> JSONResponse:
    """The closed vocabularies the stamp editor offers — served, never duplicated in the client."""
    from omli.dump.schema import load_schema
    from omli.dump.tags import load_registry_view
    schema = load_schema()
    tags = load_registry_view()
    return JSONResponse({
        "entity_types": list(schema.entity_types),
        "sensitivity": list(schema.enums.get("Sensitivity", ())),
        "ai_enhancement": list(schema.enums.get("AI_Enhancement_Level", ())),
        "status": list(schema.enums.get("Status", ())),
        "tags": list(tags.tag_ids),
        "editable": list(schema.model_proposes),
    })


@app.post("/api/mindmap/dump")
async def mindmap_dump(request: Request) -> JSONResponse:
    """Dump zone: a dropped file -> extracted text -> a full AIMLi entity stamp (a SUGGESTION).

    The gate sandwich lives in omli.dump.classify (deterministic pre/post around one local
    model call). This handler only decodes the upload, persists the bytes under var/dump/ for
    provenance, and returns a 'file' node the board renders with an editable stamp. The stamp
    is never applied truth — the human edits it on the node (Primitive 5).
    """
    import base64
    import re as _re
    from omli.dump.classify import classify_drop
    from omli.dump.extract import extract
    from omli.dump.filetypes import resolve
    from omli.dump.redact import redact_meta
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    filename = str((body or {}).get("filename") or "").strip() or "dropped-file"
    mime = str((body or {}).get("mime") or "")
    b64 = (body or {}).get("data") or ""
    data = b""
    if b64:
        try:
            data = base64.b64decode(str(b64).split(",", 1)[-1])
        except Exception:
            data = b""
    size = int((body or {}).get("size") or len(data))

    ft = resolve(filename, mime)
    handling = ft.handling if data else "metadata-only"
    # to_thread: extract parses the file and classify_drop wraps a local model call —
    # both block, so keep them off the event loop.
    ex = await asyncio.to_thread(extract, data, filename=filename, mime=mime,
                                 handling=handling)

    actor = getattr(getattr(request.state, "user", None), "username", "omli")
    now = _utcnow_iso()
    stamp = await asyncio.to_thread(
        classify_drop,
        filename=filename, mime=mime, size=size, text_preview=ex.text,
        entity_type_default=ft.entity_type, owner=actor, now_iso=now,
    )

    # persist the raw bytes for provenance (gitignored var/); metadata-only drops keep no file
    ref = ""
    if data:
        dump_dir = _REPO / "var" / "dump"
        dump_dir.mkdir(parents=True, exist_ok=True)
        safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", stamp["Lineage_ID"] + Path(filename).suffix)
        (dump_dir / safe).write_bytes(data)
        ref = f"var/dump/{safe}"

    glyph = {"Dataset": "data", "Image": "image", "Media": "media"}.get(stamp["Entity_Type"], "doc")
    node = {
        "kind": "file",
        "text": filename[:80],
        "glyph": glyph,
        # Same serve-time redaction as the board GET: the preview never crosses
        # the wire when the stamp's Sensitivity forbids it (fail closed).
        "meta": redact_meta({
            "name": filename, "mime": mime, "size": size,
            "handling": ft.handling, "method": ex.method, "ref": ref,
            "text_preview": ex.text[:600], "entity": stamp,
        }),
    }
    return JSONResponse({"ok": True, "node": node})


# --- Intake page: a standalone drag-drop uploader on the same gated dump engine ----------
# Two steps keep the human as the last decision-maker (Primitive 5): /classify returns an
# editable stamp SUGGESTION (no chain write); /commit writes the reviewed stamp as a durable
# CanonicalInput. The mindmap drop zone (/api/mindmap/dump) is unchanged.

@app.get("/intake")
def intake_page() -> FileResponse:
    """The document intake page — drag files in, pick pills, review the stamp, save to OMLi."""
    return FileResponse(_INTAKE_PAGE)


@app.get("/api/intake/config")
def intake_config() -> JSONResponse:
    """The closed vocabularies + registered projects the intake pills offer (served, not hardcoded)."""
    from omli.dump.schema import load_schema
    from omli.dump.tags import load_registry_view
    schema = load_schema()
    tags = load_registry_view()
    projects: list[str] = []
    try:
        from omli.ingest.registry import load_project_registry
        reg = load_project_registry(str(_REPO / "packs" / "projects.yaml"))
        projects = [e.name for e in reg.active]
    except Exception:
        projects = []  # config is optional here — the page still works without a project pill
    return JSONResponse({
        "entity_types": list(schema.entity_types),
        "sensitivity": list(schema.enums.get("Sensitivity", ())),
        "tags": list(tags.tag_ids),
        "projects": projects,
        "max_tags": schema.max_tags,
    })


@app.post("/api/intake/classify")
async def intake_classify(request: Request) -> JSONResponse:
    """Decode one dropped file, extract its text, and classify it (with the human's pills as hints).

    Returns the editable stamp plus the content hash + persisted byte ref the commit step needs.
    Same gate sandwich as the mindmap dump; this handler only decodes/persists and forwards hints.
    """
    import base64
    import hashlib
    import re as _re
    from omli.dump.classify import classify_drop
    from omli.dump.extract import extract
    from omli.dump.filetypes import resolve
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}
    filename = str(body.get("filename") or "").strip() or "dropped-file"
    mime = str(body.get("mime") or "")
    b64 = body.get("data") or ""
    data = b""
    if b64:
        try:
            data = base64.b64decode(str(b64).split(",", 1)[-1])
        except Exception:
            data = b""
    size = int(body.get("size") or len(data))
    sha256 = hashlib.sha256(data).hexdigest() if data else ""

    # human "get started" pills
    hints = body.get("hints") or {}
    entity_type_hint = str(hints.get("entity_type") or "")
    pod = str(hints.get("pod") or "")
    hint_tags = [str(t) for t in (hints.get("tags") or []) if str(t).strip()]
    sensitivity_floor = str(hints.get("sensitivity") or "")

    ft = resolve(filename, mime)
    handling = ft.handling if data else "metadata-only"
    # to_thread: same blocking parse + local model call as the mindmap drop above.
    ex = await asyncio.to_thread(extract, data, filename=filename, mime=mime,
                                 handling=handling)

    actor = getattr(getattr(request.state, "user", None), "username", "omli")
    now = _utcnow_iso()
    stamp = await asyncio.to_thread(
        classify_drop,
        filename=filename, mime=mime, size=size, text_preview=ex.text,
        entity_type_default=ft.entity_type, owner=actor, now_iso=now,
        entity_type_hint=entity_type_hint, pod=pod,
        hint_tags=hint_tags, sensitivity_floor=sensitivity_floor,
    )

    ref = ""
    if data:
        dump_dir = _REPO / "var" / "dump"
        dump_dir.mkdir(parents=True, exist_ok=True)
        safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", stamp["Lineage_ID"] + Path(filename).suffix)
        (dump_dir / safe).write_bytes(data)
        ref = f"var/dump/{safe}"

    return JSONResponse({
        "ok": True, "filename": filename, "mime": mime, "size": size,
        "sha256": sha256, "ref": ref, "method": ex.method, "handling": ft.handling,
        "text_preview": ex.text[:600], "stamp": stamp,
    })


@app.post("/api/intake/commit")
async def intake_commit(request: Request) -> JSONResponse:
    """Write a human-reviewed stamp into the chain as a CanonicalInput (idempotent by content hash)."""
    from omli.dump.intake import commit_document
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}
    stamp = body.get("stamp")
    sha256 = str(body.get("sha256") or "").strip()
    ref = str(body.get("ref") or "")
    if not isinstance(stamp, dict) or not stamp:
        return JSONResponse({"ok": False, "error": "stamp required"}, status_code=400)
    if not sha256:
        return JSONResponse({"ok": False, "error": "sha256 required"}, status_code=400)
    try:
        result = commit_document(stamp, content_sha256=sha256, file_ref=ref,
                                 store_path=str(_REPO / "var" / "artifacts.jsonl"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    actor = getattr(getattr(request.state, "user", None), "username", "omli")
    if result.artifact is not None:
        _append_activity({"project": "omli", "action": "intake_commit", "status": "ok",
                          "detail": f"filed {stamp.get('Entity_Name', 'document')} "
                                    f"({stamp.get('Entity_Type', '?')})",
                          "ts": _utcnow_iso()}, actor=actor)
    return JSONResponse({
        "ok": True, "deduped": result.deduped, "source_ref": result.source_ref,
        "artifact_id": result.artifact.id if result.artifact else "",
    })


# --- Dump: type-or-paste a raw brain-dump, the model sorts each line into a pool ----------
# propose-and-steer: /sort returns per-item pool suggestions (no writes); the human adjusts on
# the board; /stage writes confirmed items into a durable review queue (not their real home yet).

@app.get("/dump")
def dump_page() -> FileResponse:
    """The dump inbox — paste notes, sort into pools, adjust, stage to the review queue."""
    return FileResponse(_DUMP_PAGE)


def _registered_projects() -> list[str]:
    """Project ids the intake surfaces offer — the hub itself first, then the registry.

    Delegates to the roadmap collector (the one place that adds ``omli``: the hub is
    ``skip: true`` in the registry, so ``reg.active`` alone omits it — which is why the
    dump board's project dropdown used to be missing the hub)."""
    try:
        from omli.roadmap.collect import registered_projects
        return [p["id"] for p in registered_projects(_REPO)]
    except Exception:
        return ["omli"]


@app.get("/api/intake/pools")
def intake_pools() -> JSONResponse:
    """The pool taxonomy + phi options + tags + projects the dump board offers (served, not hardcoded)."""
    from omli.dump.sort import load_pools
    from omli.dump.tags import load_registry_view
    from omli.intake_backlog.clarify import load_checklist, question_dicts
    tax = load_pools()
    tags = load_registry_view()
    checklist = load_checklist()
    return JSONResponse({
        "pools": [{"id": p.id, "label": p.label, "description": p.description,
                   "backlog": p.backlog} for p in tax.pools],
        "phi": list(tax.phi),
        "default_phi": tax.default_phi,
        "tags": list(tags.tag_ids),
        "projects": _registered_projects(),
        "max_tags": tax.max_tags,
        "clarify": {"scope_levels": [dict(lv) for lv in checklist.scope_levels],
                    "questions": question_dicts(list(checklist.questions))},
    })


@app.post("/api/intake/sort")
async def intake_sort(request: Request) -> JSONResponse:
    """Split a raw dump and PROPOSE a pool + labels for each item (no writes — a suggestion)."""
    from omli.dump.sort import sort_dump
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    text = str((body or {}).get("text") or "")
    if not text.strip():
        return JSONResponse({"ok": False, "error": "empty dump"}, status_code=400)
    # to_thread: sort_dump makes one blocking model call per line — off the event loop
    # so a multi-line dump doesn't freeze every other page while it runs.
    # retrieve: the deterministic hub corpus ranks the tag-suggestion seed against what
    # already exists (rank-only over the approved registry set — Primitive 5; sort_item
    # degrades to no-context if the corpus is unavailable).
    try:
        from omli.mindmap.retrieve import retrieve as _retrieve
    except Exception:
        _retrieve = None
    items = await asyncio.to_thread(sort_dump, text, projects=_registered_projects(),
                                    retrieve=_retrieve)
    return JSONResponse({"ok": True, "items": items})


@app.post("/api/intake/extract")
async def intake_extract(request: Request) -> JSONResponse:
    """Pull readable text from one dropped file for the dump inbox (deterministic, NO writes).

    The dump page turns a desktop drag-drop into textarea text the human reviews before
    /sort runs — same pack-driven filetype rules and fail-closed extractor as /classify,
    but no model call, nothing persisted, nothing staged.
    """
    import base64
    from omli.dump.extract import extract
    from omli.dump.filetypes import resolve
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}
    filename = str(body.get("filename") or "").strip() or "dropped-file"
    mime = str(body.get("mime") or "")
    b64 = body.get("data") or ""
    data = b""
    if b64:
        try:
            data = base64.b64decode(str(b64).split(",", 1)[-1])
        except Exception:
            data = b""
    ft = resolve(filename, mime)
    handling = ft.handling if data else "metadata-only"
    ex = await asyncio.to_thread(extract, data, filename=filename, mime=mime,
                                 handling=handling)
    return JSONResponse({
        "ok": True, "filename": filename, "handling": ft.handling,
        "method": ex.method, "text": ex.text, "truncated": ex.truncated,
    })


# --- Suggestion attachments: pasted/dropped screenshots for the floating Suggest box ------
# The box uploads each picture here BEFORE the item is filed (persistence-before-emission):
# the bytes land in var/suggest/ content-addressed by sha256, and the item that follows
# carries only the ref. Binary never enters the artifact JSONL. Fail closed on non-images
# and oversize. Mirrors the dump board's var/ provenance path (/api/mindmap/dump), narrowed
# to the raster formats a clipboard/screenshot produces.

_SUGGEST_MAX_BYTES = 12 * 1024 * 1024   # 12 MB — a generous ceiling for one screenshot


def _sniff_image(data: bytes) -> str:
    """Return a lowercase extension for a known raster image, else "".

    Sniffed by magic number, never trusting a caller-supplied MIME label. SVG is
    deliberately excluded: it is executable markup and these bytes are served back."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"BM":
        return "bmp"
    return ""


@app.post("/api/intake/attach")
async def intake_attach(request: Request) -> JSONResponse:
    """Persist one pasted/dropped suggestion image and return its durable ref.

    Content-addressed by sha256, so re-pasting the same picture is a no-op. The Suggest
    box sends the returned ref up with the filed item; the chain keeps the ref, never the
    blob (kept out of var/artifacts.jsonl on purpose)."""
    import base64
    import hashlib
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    b64 = (body or {}).get("data") or ""
    try:
        data = base64.b64decode(str(b64).split(",", 1)[-1]) if b64 else b""
    except Exception:
        data = b""
    if not data:
        return JSONResponse({"ok": False, "error": "no image data"}, status_code=400)
    if len(data) > _SUGGEST_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "image too large (max 12 MB)"},
                            status_code=413)
    ext = _sniff_image(data)
    if not ext:
        return JSONResponse({"ok": False, "error": "not a supported image"},
                            status_code=415)

    sha = hashlib.sha256(data).hexdigest()
    suggest_dir = _REPO / "var" / "suggest"
    suggest_dir.mkdir(parents=True, exist_ok=True)
    safe = f"{sha}.{ext}"
    (suggest_dir / safe).write_bytes(data)      # content-addressed -> idempotent
    ref = f"var/suggest/{safe}"

    name = str((body or {}).get("filename") or "").strip() or f"pasted.{ext}"
    return JSONResponse({"ok": True, "ref": ref, "name": name[:120],
                         "mime": f"image/{'jpeg' if ext == 'jpg' else ext}",
                         "size": len(data), "sha256": sha})


@app.get("/api/intake/attachment/{name}")
def intake_attachment(name: str):
    """Serve a stored suggestion image by its content-addressed name (read-only).

    The name is strictly a sha256 hex + known extension, so it can only ever resolve
    inside var/suggest/ — no path element crosses the wire, no traversal."""
    import re as _re
    if not _re.fullmatch(r"[0-9a-f]{64}\.(png|jpg|gif|webp|bmp)", name or ""):
        return JSONResponse({"ok": False, "error": "bad name"}, status_code=400)
    p = _REPO / "var" / "suggest" / name
    if not p.is_file():
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    ext = name.rsplit(".", 1)[-1]
    return FileResponse(p, media_type=f"image/{'jpeg' if ext == 'jpg' else ext}")


@app.post("/api/intake/stage")
async def intake_stage(request: Request) -> JSONResponse:
    """Write human-confirmed items into the durable review queue (idempotent per pool+text)."""
    from omli.dump.sort import stage_items
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    items = (body or {}).get("items")
    if not isinstance(items, list) or not items:
        return JSONResponse({"ok": False, "error": "items required"}, status_code=400)
    result = stage_items(items, store_path=str(_REPO / "var" / "artifacts.jsonl"))
    actor = getattr(getattr(request.state, "user", None), "username", "omli")
    # Promote step, first half: route backlog-pool items into their project backlogs
    # (items without a project stay artifact-only and surface as Unassigned on /backlog).
    from omli.intake_backlog.store import stage_to_backlog
    from omli.viz import backlog_routes as _blr
    backlog = stage_to_backlog(items, hub=_blr.HUB_PATH, actor=actor)
    if result.staged:
        detail = f"queued {result.staged} item(s) from a dump"
        if backlog["upserted"]:
            detail += (f"; backlog: {backlog['ready']} ready, "
                       f"{backlog['clarifying']} clarifying")
        _append_activity({"project": "omli", "action": "intake_stage", "status": "ok",
                          "detail": detail, "ts": _utcnow_iso()}, actor=actor)
    return JSONResponse({"ok": True, "staged": result.staged, "deduped": result.deduped,
                         "artifact_ids": list(result.artifact_ids), "backlog": backlog})


@app.get("/api/intake/history")
def intake_history(pool: str = "", project: str = "", q: str = "",
                   limit: int = 200) -> JSONResponse:
    """Read back what /dump has staged, and what still needs a human answer (NO writes).

    The board's sort step persists nothing, so before this existed a refresh looked like
    data loss even though every STAGED item was safe in the chain. This is the mirror of
    /api/intake/stage: same items, read from the artifact store (Primitive 3).
    """
    from omli.dump import history
    items = history.staged_items(
        store_path=_REPO / "var" / "artifacts.jsonl", hub=_REPO,
        pool=pool, project=project, query=q, limit=limit,
    )
    return JSONResponse({
        "ok": True,
        "items": items,
        "needs_input": [i for i in items if i["needs_input"]],
        "counts": history.counts(items),
    })


@app.get("/api/mindmap/{map_id}/checkpoints")
def mindmap_checkpoints(map_id: str) -> JSONResponse:
    """The append-only checkpoint lineage for a board (read-only audit view)."""
    from omli.mindmap.checkpoint import list_checkpoints
    try:
        chain = list_checkpoints(map_id, store_path=_REPO / "var" / "artifacts.jsonl")
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "checkpoints": chain})


@app.get("/api/mindmap/{map_id}/checkpoints/{checkpoint_id}")
def mindmap_checkpoint_payload(map_id: str, checkpoint_id: str) -> JSONResponse:
    """One checkpoint's board snapshot — the read side of unsaved-draft recovery."""
    from omli.mindmap.checkpoint import checkpoint_payload
    try:
        board = checkpoint_payload(map_id, checkpoint_id,
                                   store_path=_REPO / "var" / "artifacts.jsonl")
    except KeyError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "board": board})


@app.post("/api/mindmap/{map_id}/restore")
async def mindmap_restore(map_id: str, request: Request) -> JSONResponse:
    """Recover a lost working draft from a checkpoint.

    Only the mutable scratch draft moves; the checkpoint chain is never rewritten
    (Primitive 4). Recovery is therefore auditable in both directions — the chain still
    shows every snapshot, including the ones the user rolled away from.
    """
    from omli.mindmap.checkpoint import restore_working_draft
    body = await request.json() if await request.body() else {}
    checkpoint_id = str((body or {}).get("checkpoint_id") or "").strip()
    if not checkpoint_id:
        return JSONResponse({"ok": False, "error": "checkpoint_id is required"},
                            status_code=400)
    try:
        out = restore_working_draft(map_id, checkpoint_id,
                                    store_path=_REPO / "var" / "artifacts.jsonl")
    except KeyError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _append_activity({"project": "omli", "action": "mindmap_restore", "status": "ok",
                      "detail": f"restored {map_id} from checkpoint {checkpoint_id[:12]}"})
    return JSONResponse({"ok": True, **out})


@app.post("/api/mindmap/save")
async def mindmap_save(request: Request) -> JSONResponse:
    """Save a board and record who changed what.

    Choreography, not orchestration: this handler reacts to one save by diffing
    against the prior snapshot, stamping per-node attribution, persisting the
    snapshot, then appending immutable edit events (the durable attribution truth)
    and emitting them live. No engine sequences anything.
    """
    import dataclasses
    from omli.dump.redact import restore_meta_preview
    from omli.mindmap.diff import apply_attribution, diff_maps
    from omli.mindmap.events import EditStore
    from omli.mindmap.models import MindMap
    from omli.mindmap.store import load_map, save_map
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or not body.get("id"):
        return JSONResponse({"ok": False, "error": "map id required"}, status_code=400)

    user = getattr(request.state, "user", None)
    actor_uid = user.uid if user else ""
    actor_name = user.username if user else "anonymous"
    at = _utcnow_iso()

    try:
        nxt = MindMap.from_dict(body)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    try:
        prev = load_map(nxt.id)
    except Exception:
        prev = None  # new map, or unreadable prior snapshot

    if prev is not None:
        # Wash-back guard: the board GET redacts text_preview at serve time, so
        # a client round-trip echoes '[redacted: <level>]' back on save.
        # Persisting that would destroy the stored plaintext preview — restore
        # it from the prior snapshot instead (the same restore-from-prev move
        # apply_attribution makes below for attribution the client dropped).
        prev_meta = {n.id: n.meta for n in prev.nodes}
        nxt = dataclasses.replace(nxt, nodes=tuple(
            dataclasses.replace(n, meta=restore_meta_preview(n.meta, prev_meta.get(n.id)))
            for n in nxt.nodes))

    ops = diff_maps(prev, nxt, actor_uid=actor_uid, actor_name=actor_name)
    edits = EditStore()
    prior_nodes = edits.summary_for_map(nxt.id)["nodes"]
    stamped = apply_attribution(nxt, ops, prior_nodes, actor_name, at)

    try:
        save_map(stamped)                       # persist snapshot (validates id)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    recs = edits.append(nxt.id, ops, at=at)     # persist attribution truth, then emit
    for rec in recs:
        _broadcast_mindmap_event(rec)
    if ops:
        _append_activity({"project": "omli", "action": "mindmap_edit", "status": "ok",
                          "detail": f"edited {nxt.name} ({len(ops)} changes)",
                          "ts": at}, actor=actor_name)
    # Auto-checkpoint: append an immutable snapshot -> spec -> recommendation chain to
    # the shared artifact store. Best-effort and deduped — a save that did not change
    # the board writes nothing, and a checkpoint failure never fails the working-draft
    # save (persistence-before-emission: the draft is already durable above).
    checkpoint: dict = {}
    try:
        from omli.mindmap.checkpoint import checkpoint_board
        checkpoint = checkpoint_board(stamped, store_path=_REPO / "var" / "artifacts.jsonl")
    except Exception as exc:  # never let checkpointing break a save
        checkpoint = {"created": False, "error": str(exc)}
    return JSONResponse({"ok": True, "id": stamped.id, "changes": len(ops),
                         "checkpoint": checkpoint})


@app.post("/api/mindmap/from_project")
async def mindmap_from_project(request: Request) -> JSONResponse:
    """Auto-generate a registered project's concept map (+ RAG ladder) into the library.

    Deterministic crawl by default; ``ai: true`` runs the gated "let OMLi decide" model
    pass (local Ollama -> headless Claude -> offline). Saves both boards so they persist
    in the library, and returns them so the canvas can open one immediately."""
    from omli.mindmap.project_map import build_project_map, decide_generate
    from omli.mindmap.store import save_map
    from omli.roadmap.collect import project_dir
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    project_id = str(body.get("project_id") or body.get("project") or "").strip()
    if not project_id:
        return JSONResponse({"ok": False, "error": "project_id required"}, status_code=400)
    path = project_dir(project_id)
    if not path:
        return JSONResponse({"ok": False, "error": f"unknown project: {project_id}"},
                            status_code=404)
    include_rag = bool(body.get("rag", True))
    ai = bool(body.get("ai", False))
    save = bool(body.get("save", True))
    gen = decide_generate(project_id, path) if ai else None
    try:
        res = build_project_map(project_id, path, generate=gen, include_rag=include_rag,
                                root=_REPO)
    except Exception as exc:  # never let generation crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    if not res.get("ok"):
        return JSONResponse(res, status_code=400)
    saved: list[str] = []
    if save:
        try:
            saved.append(save_map(res["map"]))
            if res.get("rag"):
                saved.append(save_map(res["rag"]))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        actor = getattr(getattr(request.state, "user", None), "username", "omli")
        _append_activity({"project": project_id, "action": "mindmap_generate", "status": "ok",
                          "detail": f"auto-generated boards for {project_id} ({res['source']})",
                          "ts": _utcnow_iso()}, actor=actor)
    return JSONResponse({**res, "saved": saved})


@app.post("/api/mindmap/self_model")
async def mindmap_self_model(request: Request) -> JSONResponse:
    """Build a project's "how it works" board — its authored doctrine spine with the
    project's real modules hung under each pillar — into the library.

    The doctrine is DATA at ``context/<project_id>.self-model.yaml`` (Primitive 1: no
    doctrine is named in code). Deterministic by default; ``ai: true`` runs the gated
    "let OMLi decide" pass (which can only add a summary/themes/links between existing
    nodes, never the last word). Saves the board so the canvas can open it immediately."""
    from omli.mindmap.self_model import build_self_model, load_doctrine
    from omli.mindmap.project_map import decide_generate
    from omli.mindmap.store import save_map
    from omli.roadmap.collect import project_dir
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    project_id = str(body.get("project_id") or body.get("project") or "").strip()
    if not project_id:
        return JSONResponse({"ok": False, "error": "project_id required"}, status_code=400)
    path = project_dir(project_id)
    if not path:
        return JSONResponse({"ok": False, "error": f"unknown project: {project_id}"},
                            status_code=404)
    doc_path = _REPO / "context" / f"{project_id}.self-model.yaml"
    if not doc_path.is_file():
        return JSONResponse({"ok": False,
                             "error": f"no self-model doctrine for {project_id}"},
                            status_code=404)
    save = bool(body.get("save", True))
    gen = decide_generate(project_id, path) if bool(body.get("ai", False)) else None
    try:
        doctrine = load_doctrine(doc_path)
        res = build_self_model(doctrine, project_id, path, generate=gen)
    except Exception as exc:  # never let generation crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    saved: list[str] = []
    if save:
        try:
            saved.append(save_map(res["map"]))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        actor = getattr(getattr(request.state, "user", None), "username", "omli")
        _append_activity({"project": project_id, "action": "mindmap_self_model",
                          "status": "ok",
                          "detail": f"built how-it-works board for {project_id} "
                                    f"({res['attached']} modules, {res['source']})",
                          "ts": _utcnow_iso()}, actor=actor)
    return JSONResponse({**res, "saved": saved})


@app.post("/api/mindmap/ds_atlas")
async def mindmap_ds_atlas(request: Request) -> JSONResponse:
    """Build the Method Atlas board — an authored DS concept graph with typed edges
    — into the library, so ``/mindmap?map=ds-atlas`` can open it.

    The atlas is DATA at ``context/ds-atlas.yaml`` (Primitive 1: no concept is named
    in code). Fully deterministic (no model call). Saves the board so the canvas can
    open it immediately; returns it too."""
    from omli.mindmap.ds_atlas import build_ds_atlas, load_atlas
    from omli.mindmap.store import save_map
    atlas_path = _REPO / "context" / "ds-atlas.yaml"
    if not atlas_path.is_file():
        return JSONResponse({"ok": False, "error": "no ds-atlas.yaml authored"},
                            status_code=404)
    save = True
    try:
        body = await request.json()
        if isinstance(body, dict):
            save = bool(body.get("save", True))
    except Exception:
        pass
    try:
        atlas = load_atlas(atlas_path)
        res = build_ds_atlas(atlas, repo_root=_REPO)
    except Exception as exc:  # never let a bad edit crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    saved: list[str] = []
    if save:
        try:
            saved.append(save_map(res["map"]))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        actor = getattr(getattr(request.state, "user", None), "username", "omli")
        _append_activity({"project": "omli", "action": "mindmap_ds_atlas",
                          "status": "ok",
                          "detail": f"built Method Atlas board "
                                    f"({res['areas']} areas, {res['concepts']} concepts, "
                                    f"{res['edges']} edges)",
                          "ts": _utcnow_iso()}, actor=actor)
    return JSONResponse({**res, "saved": saved})


@app.post("/api/presence/heartbeat")
async def presence_heartbeat(request: Request) -> JSONResponse:
    """Record a peer's live cursor/selection on a surface; return + broadcast the roster."""
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    surface = str((body or {}).get("surface", "")).strip()
    if not surface:
        return JSONResponse({"ok": False, "error": "surface required"}, status_code=400)
    cursor = (body or {}).get("cursor")
    selection = (body or {}).get("selection")
    roster = _presence.heartbeat(
        user.uid, user.username, surface,
        cursor=cursor if isinstance(cursor, dict) else None,
        selection=str(selection) if selection else None,
        editing=bool((body or {}).get("editing")),
    )
    payload = {"surface": surface, "roster": roster}
    for q in list(_presence_subscribers):
        try:
            q.put_nowait(payload)
        except Exception:
            pass
    return JSONResponse({"ok": True, "roster": roster})


@app.get("/api/presence/stream")
async def presence_stream(request: Request, surface: str = "") -> StreamingResponse:
    q: asyncio.Queue = asyncio.Queue()
    _presence_subscribers.add(q)

    async def gen():
        yield _sse("presence", {"surface": surface, "roster": _presence.roster(surface)})
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=10)
                    if not surface or payload.get("surface") == surface:
                        yield _sse("presence", payload)
                except asyncio.TimeoutError:
                    # re-emit so stale peers age out on the client too
                    yield _sse("presence", {"surface": surface,
                                            "roster": _presence.roster(surface)})
        finally:
            _presence_subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/mindmap/{map_id}/attribution")
def mindmap_attribution(map_id: str) -> JSONResponse:
    """Per-node attribution summary (last editor, edit count, magnitude) + editor totals."""
    from omli.mindmap.events import EditStore
    return JSONResponse({"ok": True, "map_id": map_id,
                         "attribution": EditStore().summary_for_map(map_id)})


@app.get("/api/mindmap/events/stream")
async def mindmap_events_stream(request: Request, map_id: str = "") -> StreamingResponse:
    """Live edit events for one board, so peers' changes flash on every open canvas."""
    q: asyncio.Queue = asyncio.Queue()
    _mindmap_subscribers.add(q)

    async def gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    rec = await asyncio.wait_for(q.get(), timeout=15)
                    if not map_id or rec.get("map_id") == map_id:
                        yield _sse("mindmap_edit", rec)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _mindmap_subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/mindmap/op")
async def mindmap_live_op(request: Request) -> JSONResponse:
    """Broadcast one live edit op to every open canvas on the same board.

    Ephemeral by design: durable truth still flows through /api/mindmap/save
    (diff -> attribution -> snapshot). This is the low-latency path that lets
    peers see adds/moves/deletes as they happen — last-writer-wins per node,
    write order defined by arrival at this single endpoint. Rides the same
    SSE bus as attribution events; clients tell them apart by `live_op`."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    map_id = str(body.get("map_id", "")).strip()
    op = body.get("op")
    if not map_id or not isinstance(op, dict):
        return JSONResponse({"ok": False, "error": "map_id and op required"}, status_code=400)
    try:
        if len(json.dumps(op)) > 300_000:      # image nodes are downscaled client-side
            return JSONResponse({"ok": False, "error": "op too large"}, status_code=413)
    except Exception:
        return JSONResponse({"ok": False, "error": "op not serializable"}, status_code=400)
    user = getattr(request.state, "user", None)
    _broadcast_mindmap_event({
        "map_id": map_id, "live_op": op,
        "client": str(body.get("client", ""))[:32],
        "actor": (user.username if user else "anonymous"),
        "ts": _utcnow_iso(),
    })
    return JSONResponse({"ok": True})


def dispatch_mindmap_expand(body, *, generate=None) -> dict:
    """Route a /api/mindmap/expand request.

    A full board payload (carries ``nodes``/``edges``) goes to the board-aware
    recommender; the legacy ``{"text": ...}`` payload keeps the single-idea
    expand path. Pure + synchronous so the routing is unit-testable without the
    HTTP layer. Raises ``ValueError`` on bad input (mapped to 400 by the caller).
    """
    from omli.mindmap.expand import expand_idea
    from omli.mindmap.models import MindMap
    from omli.mindmap.recommend import recommend

    if not isinstance(body, dict):
        raise ValueError("expected object")
    if "nodes" in body or "edges" in body:
        graph = MindMap.from_dict(body)
        n = max(1, min(8, int(body.get("n") or 3)))   # how many options to fan out (radial = 5)
        result = recommend(graph, focus_id=body.get("focus_id"), n=n, generate=generate)
        return {"mode": "recommend", **result}
    text = str(body.get("text", "")).strip()
    if not text:
        raise ValueError("text required")
    return {"mode": "expand", **expand_idea(text, generate=generate)}


@app.post("/api/mindmap/expand")
async def mindmap_expand(request: Request) -> JSONResponse:
    """Expand one idea, or — if a full board is posted — recommend board-aware
    next ideas. One model call either way, gated on both sides. Local-first:
    the ladder tries small fast registry models; `body.model` ("opus"/"fable")
    escalates through the subscription Claude CLI on explicit user request."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    gen = _mindmap_generate_for(str((body or {}).get("model") or "") if isinstance(body, dict) else "")
    try:
        # to_thread: the consult blocks on retrieval + a model call — off the event
        # loop so SSE streams and other pages keep breathing while it thinks.
        result = await asyncio.to_thread(dispatch_mindmap_expand, body, generate=gen)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # never let an expansion crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    _stamp_brain_source(result, gen)
    return JSONResponse({"ok": True, **result})


def _stamp_brain_source(result: dict, gen) -> None:
    """Report honestly which brain answered (and what any earlier rungs said)."""
    used = getattr(gen, "used", None)
    if used:
        result["source"] = used
    errors = getattr(gen, "errors", None)
    if errors:
        result["model_errors"] = list(errors)


# Explicit escalation targets offered by the canvas. Values are Claude CLI model
# aliases — the CLI runs on the subscription login (claude_cli strips API keys),
# so escalation never touches a metered API.
_ESCALATION_CLI = {"opus": "opus", "fable": "fable"}


def _mindmap_generate_for(model: str = ""):
    """Resolve the consult brain. No model → the local-first ladder (small fast
    registry models, short per-rung timeouts). An escalation alias → one call
    through the subscription Claude CLI. Any other value → that registry model."""
    from omli.mindmap.brain import LadderGenerate, mindmap_generate, mindmap_ladder

    registry = _REPO / "packs" / "backlog" / "registry.yaml"
    model = (model or "").strip().lower()
    if not model:
        return mindmap_ladder(registry)
    cli = _ESCALATION_CLI.get(model)
    if cli:
        from omli.models.errors import ModelError
        from omli.viz.claude_cli import run_claude

        def cli_generate(prompt: str) -> str:
            ok, text = run_claude(prompt, _REPO, timeout=180, model=cli)
            if not ok:
                raise ModelError(text)
            return text

        return LadderGenerate([(f"claude/{cli}", cli_generate)])
    return mindmap_generate(registry, model_id=model) or mindmap_ladder(registry)


def _mindmap_brain():
    """Back-compat seam for older callers: the local-first ladder brain."""
    return _mindmap_generate_for("")


@app.post("/api/mindmap/analyze")
async def mindmap_analyze(request: Request) -> JSONResponse:
    """Critique a focused idea against the board. One gated model call, offline fallback."""
    from omli.mindmap.analyze import analyze
    from omli.mindmap.models import MindMap

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or "nodes" not in body:
        return JSONResponse({"ok": False, "error": "board required"}, status_code=400)
    gen = _mindmap_generate_for(str(body.get("model") or ""))
    try:
        board = MindMap.from_dict(body)
        result = await asyncio.to_thread(
            analyze, board, focus_id=body.get("focus_id"), generate=gen)
    except Exception as exc:  # never let analysis crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    _stamp_brain_source(result, gen)
    return JSONResponse({"ok": True, **result})


def _project_brief(project_id: str):
    """One project's OMLi brief (from the artifact store) for the conversation
    construct, or None if it isn't ingested / can't be read."""
    try:
        from omli.viz.interact import _briefs

        briefs = _briefs([project_id])
        return briefs[0] if briefs else None
    except Exception:
        return None


@app.post("/api/mindmap/ask_project")
async def mindmap_ask_project(request: Request) -> JSONResponse:
    """Ask a registered project about a focused idea (single-turn conversation
    construct). Default-deny: the project must be in packs/projects.yaml."""
    from omli.mindmap.ask_project import ask_project
    from omli.mindmap.models import MindMap

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or "nodes" not in body:
        return JSONResponse({"ok": False, "error": "board required"}, status_code=400)
    project_id = str(body.get("project_id") or "").strip()
    if not project_id:
        return JSONResponse({"ok": False, "error": "project_id required"}, status_code=400)

    # Default-deny: only a project registered in packs/projects.yaml can be asked.
    try:
        from omli.ingest.registry import load_project_registry

        reg = load_project_registry(_REPO / "packs" / "projects.yaml")
        if not any(e.name == project_id for e in reg.entries):
            return JSONResponse({"ok": False, "error": f"unknown project {project_id!r}"},
                                status_code=404)
    except Exception:
        pass  # registry unreadable → don't block; the answer path is still offline-safe

    try:
        board = MindMap.from_dict(body)
        result = ask_project(board, project_id, focus_id=body.get("focus_id"),
                             generate=_mindmap_brain(), brief=_project_brief(project_id))
    except Exception as exc:  # never let the ask crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "project": project_id, **result})


def _mindmap_generators():
    """(text_generate, vision_generate) resolved from the registry.

    Both are injectable seams for `interpret_board`; the model is never named in
    this code (HARD CONSTRAINT #1). The vision seam is None when no registry entry
    advertises `capabilities.vision`, so the interpreter reads text only and the
    canvas reports that images went un-read rather than failing."""
    from omli.models.ollama import OllamaModel
    from omli.models.registry import load_registry

    try:
        reg = load_registry(_REPO / "packs" / "backlog" / "registry.yaml")
        ollama = [e for e in reg if e.adapter == "ollama"]
    except Exception:
        return None, None
    text_entry = next((e for e in ollama if e.model_id == "llama3.1-8b"), None) \
        or (ollama[0] if ollama else None)
    vision_entry = next((e for e in ollama if e.capabilities.vision), None)
    text_gen = None
    if text_entry is not None:
        text_gen = OllamaModel(model=text_entry.serving_tag,
                               host=text_entry.endpoint, timeout_s=120).generate
    vision_gen = None
    if vision_entry is not None:
        vm = OllamaModel(model=vision_entry.serving_tag,
                         host=vision_entry.endpoint, timeout_s=180)
        vision_gen = lambda prompt, images: vm.generate(prompt, images=images)  # noqa: E731
    return text_gen, vision_gen


@app.post("/api/mindmap/interpret")
async def mindmap_interpret(request: Request) -> JSONResponse:
    """Read the whole board (nodes, edges, shapes, images) and return a read-only
    interpretation. One model call, gated on both sides; never mutates the board
    and never crashes the canvas (offline fallback on any failure)."""
    from omli.mindmap.interpret import interpret_board
    from omli.mindmap.models import MindMap

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or "nodes" not in body:
        return JSONResponse({"ok": False, "error": "board required"}, status_code=400)
    try:
        board = MindMap.from_dict(body)
        text_gen, vision_gen = _mindmap_generators()
        result = interpret_board(board, generate=text_gen, vision_generate=vision_gen)
    except Exception as exc:  # never let interpretation crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **result})


@app.post("/api/mindmap/chat")
async def mindmap_chat(request: Request) -> JSONResponse:
    """One per-node chat turn: the model observes the board and refreshes suggestions.

    Body: {nodes, edges, focus_id, message, history:[{role,content}...]}. Conversation
    history is ephemeral (held by the client); the server persists nothing here."""
    from omli.mindmap.chat import chat_turn
    from omli.mindmap.models import MindMap
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    try:
        graph = MindMap.from_dict(body)
        result = chat_turn(graph, body.get("focus_id"),
                           message=body.get("message", ""), history=body.get("history"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # never let a chat turn crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **result})


@app.post("/api/mindmap/icon")
async def mindmap_icon(request: Request) -> JSONResponse:
    from omli.mindmap.icon import icon_for
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    text = str((body or {}).get("text", ""))
    glyph = str((body or {}).get("glyph", ""))
    return JSONResponse({"ok": True, "icon": icon_for(text, glyph)})


_ICON_NAMES_CACHE: list[str] = []


def _tabler_names() -> list[str]:
    """Sorted Tabler icon names (filenames sans .svg), cached after first scan."""
    if not _ICON_NAMES_CACHE and _TABLER_DIR.is_dir():
        _ICON_NAMES_CACHE.extend(sorted(p.stem for p in _TABLER_DIR.glob("*.svg")))
    return _ICON_NAMES_CACHE


@app.get("/api/icons")
def icons(q: str = "", limit: int = 160) -> JSONResponse:
    """List vendored Tabler icon names (optionally substring-filtered by `q`).

    The picker renders thumbnails from /assets/icons/tabler/<name>.svg; this just
    supplies the names so the grid can lazy-load and search without shipping a
    5k-entry manifest to the page.
    """
    names = _tabler_names()
    ql = q.strip().lower()
    matched = [n for n in names if ql in n] if ql else names
    limit = max(1, min(1000, int(limit or 160)))
    return JSONResponse({"ok": True, "base": "/assets/icons/tabler/",
                         "total": len(matched), "icons": matched[:limit]})


@app.post("/api/mindmap/launch")
async def mindmap_launch(request: Request) -> JSONResponse:
    """Build a board spec and open the policy default terminal (packs/engine_policy.yaml)."""
    from omli.mindmap.models import MindMap
    from omli.mindmap.spec import build_spec
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    try:
        graph = MindMap.from_dict(body)
        prompt = build_spec(graph)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    engine, _emp = _interactive_engine_default()
    ok = _open_claude_terminal(_REPO, prompt)
    # Always return the prompt so the UI can show/copy it even if no terminal opened.
    return JSONResponse({"ok": ok, "prompt": prompt, "engine": engine})


# --- RAG pipeline ladder: catalog, validate, dry-run -----------------------------
# Two-segment paths (/rag/...) so they never collide with GET /api/mindmap/{map_id}.

@app.get("/api/mindmap/rag/catalog")
def mindmap_rag_catalog() -> JSONResponse:
    """Rung-binding catalog: source projects (projects.yaml) + agent models (registry)."""
    from omli.mindmap.rag_ladder import list_catalog
    cat = list_catalog(_REPO)
    return JSONResponse({"ok": True, **cat})


@app.post("/api/mindmap/rag/validate")
async def mindmap_rag_validate(request: Request) -> JSONResponse:
    """Validate the RAG ladder on a board (acyclic flow, bound source/agent, output)."""
    from omli.mindmap.models import MindMap
    from omli.mindmap.rag_ladder import validate_ladder
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    try:
        graph = MindMap.from_dict(body)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **validate_ladder(graph)})


@app.post("/api/mindmap/rag/run")
async def mindmap_rag_run(request: Request) -> JSONResponse:
    """Dry-run the ladder over real project corpora + one Ollama call per agent.

    Degrades to a deterministic offline answer if no model is reachable, so the
    canvas never stalls (same contract as /api/mindmap/expand)."""
    from omli.mindmap.models import MindMap
    from omli.mindmap.rag_ladder import execute_ladder
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    query = str(body.get("query", "")).strip()
    try:
        graph = MindMap.from_dict(body)
        result = execute_ladder(graph, query)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # never let a dry-run crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result)


# --- mind-map: roadmap creator (horizontal tree, one model call per branch) -------

@app.post("/api/mindmap/roadmap/expand")
async def mindmap_roadmap_expand(request: Request) -> JSONResponse:
    """Expand one roadmap branch into detail + sub-branches. One model call,
    deterministic offline fallback — the roadmap never stalls (same contract
    as /api/mindmap/expand).

    Unlike the ideation canvas, this defaults to the LOCAL model seam (Ollama
    via expand._default_generate) — the roadmap is a local-first tool. Set
    $OMLI_MINDMAP_MODEL to route branches through the registry brain instead.

    Two-segment path (/roadmap/expand) so it never collides with /api/mindmap/{map_id}."""
    from omli.mindmap.roadmap import expand_branch
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    goal = str(body.get("goal", "")).strip()
    text = str(body.get("text", "")).strip()
    if not goal and not text:
        return JSONResponse({"ok": False, "error": "goal or text required"}, status_code=400)
    path = body.get("path") if isinstance(body.get("path"), list) else []
    avoid = body.get("avoid") if isinstance(body.get("avoid"), list) else []
    brain = _mindmap_brain() if os.environ.get("OMLI_MINDMAP_MODEL") else None
    try:
        result = expand_branch(goal, text, path=path, n=int(body.get("n") or 4),
                               avoid=avoid, generate=brain)
    except Exception as exc:  # never let an expansion crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **result})


# --- mind-map: project-component palette + chat-interview auto-designer -----------

@app.get("/api/mindmap/components/list")
def mindmap_components(project: str = "") -> JSONResponse:
    """A project's components (packages/modules/entrypoints/docs/data) as palette items.

    Two-segment path (/components/list) so it never collides with /api/mindmap/{map_id}."""
    from omli.mindmap.components import list_components
    if not project.strip():
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    return JSONResponse(list_components(project.strip(), root=_REPO))


@app.post("/api/mindmap/autodesign/interview")
async def mindmap_autodesign_interview(request: Request) -> JSONResponse:
    """Next short interview question for an idea (or done after ~3), model + offline."""
    from omli.mindmap.autodesign import interview_next
    from omli.mindmap.expand import _default_generate
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    idea = str(body.get("idea", "")).strip()
    answers = body.get("answers") or body.get("transcript") or []
    if not isinstance(answers, list):
        answers = []
    gen = None
    try:
        gen = _default_generate()
    except Exception:
        gen = None
    result = interview_next(idea, answers, generate=gen)
    return JSONResponse({"ok": True, **result})


@app.post("/api/mindmap/autodesign/build")
async def mindmap_autodesign_build(request: Request) -> JSONResponse:
    """Turn an idea + interview answers into a starter board (RAG ladder or mind map)."""
    from omli.mindmap.autodesign import auto_design
    from omli.mindmap.expand import _default_generate
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    idea = str(body.get("idea", "")).strip()
    answers = body.get("answers") or []
    if not isinstance(answers, list):
        answers = []
    project = body.get("project") if isinstance(body.get("project"), dict) else None
    gen = None
    try:
        gen = _default_generate()
    except Exception:
        gen = None
    try:
        result = auto_design(idea, answers, project=project, generate=gen)
    except Exception as exc:  # never let auto-design crash the canvas
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result)


@app.post("/api/mindmap/dossier")
async def mindmap_dossier(request: Request) -> JSONResponse:
    """Generate a full project dossier (SRS/plans/CI-CD/deck/blog/branding) for a project.

    Offline by default (deterministic builders — fast); pass ``ai: true`` to enrich the
    prose with a model (slower). The dossier module is imported lazily and degrades to a
    clean error if it is not present, so this route never breaks server startup."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    project = str((body or {}).get("project", "")).strip() if isinstance(body, dict) else ""
    if not project:
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    ai = bool((body or {}).get("ai", False))
    try:
        from omli.artifacts import ArtifactStore
        from omli.context.composer import hub_root
        from omli.dossier.generate import generate_dossier
        from omli.dossier.sources import NoInputError
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"dossier module unavailable: {exc}"},
                            status_code=501)
    try:
        hub = hub_root()
        store = ArtifactStore.from_log(hub / "var" / "artifacts.jsonl")
        res = generate_dossier(project, store, hub, offline=not ai)
    except NoInputError:
        return JSONResponse({"ok": False,
                             "error": f"{project} has not been ingested yet — run OMLi ingest first"},
                            status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **res.to_dict()})


# --- chain-of-thought: real-time decision tree (model/connection agnostic) -------
@app.get("/cot")
def cot_page() -> FileResponse:
    """The real-time chain-of-thought decision tree (grows downward as it reasons)."""
    return FileResponse(_COT_PAGE)


@app.get("/api/cot/list")
def cot_list() -> JSONResponse:
    from omli.cot import list_traces
    return JSONResponse({"traces": list_traces()})


@app.post("/api/cot/think")
async def cot_think(request: Request) -> JSONResponse:
    """Run one reasoning trace and return the whole decision tree (non-streaming)."""
    from omli.cot import run_reasoning
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    question = str(body.get("question", "")).strip()
    if not question:
        return JSONResponse({"ok": False, "error": "question required"}, status_code=400)
    provider = str(body.get("provider", "echo")).strip() or "echo"
    model = str(body.get("model", "stub-local")).strip() or "stub-local"
    try:
        trace, refs = run_reasoning(question, provider=provider, model=model)
    except Exception as exc:  # never let a reasoning run crash the server
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "trace": trace.to_dict(), "artifacts": refs})


@app.post("/api/cot/continue")
async def cot_continue(request: Request) -> JSONResponse:
    """Extend an existing tree with a steered continuation (returns the NEW nodes)."""
    from omli.cot import run_continuation
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    question = str(body.get("question", "")).strip()
    nodes = body.get("nodes")
    if not question or not isinstance(nodes, list) or not nodes:
        return JSONResponse({"ok": False, "error": "question and nodes required"},
                            status_code=400)
    steer = str(body.get("steer", ""))
    from_id = body.get("from_id")
    from_id = str(from_id) if from_id else None
    prior_trace_id = str(body.get("prior_trace_id", ""))
    provider = str(body.get("provider", "echo")).strip() or "echo"
    model = str(body.get("model", "stub-local")).strip() or "stub-local"
    try:
        trace, refs = run_continuation(question, nodes, steer, from_id=from_id,
                                       prior_trace_id=prior_trace_id,
                                       provider=provider, model=model)
    except Exception as exc:  # never let a continuation crash the server
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "trace": trace.to_dict(), "artifacts": refs})


@app.post("/api/cot/suggest")
async def cot_suggest(request: Request) -> JSONResponse:
    """AI next-step steer suggestions grounded in the tree so far (the pills)."""
    from omli.cot import run_suggestions
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    question = str(body.get("question", "")).strip()
    nodes = body.get("nodes") if isinstance(body.get("nodes"), list) else []
    if not question:
        return JSONResponse({"ok": False, "error": "question required"}, status_code=400)
    provider = str(body.get("provider", "echo")).strip() or "echo"
    model = str(body.get("model", "stub-local")).strip() or "stub-local"
    try:
        suggestions = run_suggestions(question, nodes, provider=provider, model=model)
    except Exception as exc:  # never let suggestion generation crash the server
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "suggestions": suggestions})


@app.get("/api/cot/stream")
async def cot_stream(request: Request, question: str, provider: str = "echo",
                     model: str = "stub-local", delay: float = 0.35) -> StreamingResponse:
    """SSE: reason about a question and trickle each tree node out so the page grows live.

    The model call is resolved through the factory seam (provider/model strings only), so
    this is model- and connection-agnostic; the nodes are then paced out with ``delay``
    seconds between them so the tree animates downward — the same compute-then-trickle
    pattern as /api/stream.
    """
    from omli.cot import run_reasoning

    async def gen():
        q = (question or "").strip()
        if not q:
            yield _sse("error", {"error": "question required"})
            return
        try:
            trace, refs = await asyncio.to_thread(
                run_reasoning, q, provider=provider, model=model)
        except Exception as exc:
            yield _sse("error", {"error": str(exc)})
            return
        yield _sse("trace_start", {"id": trace.id, "question": trace.question,
                                   "provider": trace.provider, "model": trace.model,
                                   "source": trace.source})
        for node in trace.nodes:
            if await request.is_disconnected():
                break
            yield _sse("node", node.to_dict())
            await asyncio.sleep(max(0.0, delay))
        yield _sse("trace_complete", {"id": trace.id, "conclusion": trace.conclusion,
                                      "source": trace.source, "artifacts": refs,
                                      "node_count": len(trace.nodes)})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/cot/save")
async def cot_save(request: Request) -> JSONResponse:
    """Persist an externally-authored decision tree so it loads/replays in /cot.

    The think/stream routes only persist model-produced traces; this is the
    write seam for trees assembled elsewhere (e.g. a side-by-side comparison),
    mirroring /api/mindmap/save. Body = a full ``ThoughtTrace.to_dict()`` with an
    ``id``; nodes carry ``parent_id``/``depth`` so the page lays the tree out.
    """
    from omli.cot import ThoughtTrace, save_trace
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or not body.get("id"):
        return JSONResponse({"ok": False, "error": "trace id required"}, status_code=400)
    try:
        trace = ThoughtTrace.from_dict(body)
        save_trace(trace)
    except (ValueError, KeyError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "id": trace.id})


# Dynamic {trace_id} is declared LAST so it never shadows /api/cot/list|think|stream.
@app.get("/api/cot/{trace_id}")
def cot_get(trace_id: str) -> JSONResponse:
    from omli.cot import load_trace
    try:
        trace = load_trace(trace_id)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "trace": trace.to_dict()})


@app.post("/api/chat")
async def chat(request: Request) -> JSONResponse:
    """Answer a question about the current run, grounded in OMLi's own corpus.

    RAG over the hub's TF-IDF index (artifacts + docs) feeds a local Ollama model;
    falls back to a deterministic snippet answer when no model is reachable, so the
    run-summary chat box always responds. One model call, no client paths involved.
    """
    from omli.viz.chat import answer_question
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    question = str(body.get("question", "")).strip()
    if not question:
        return JSONResponse({"ok": False, "error": "question required"}, status_code=400)
    history = body.get("history") if isinstance(body.get("history"), list) else None
    run_summary = str(body.get("run_summary", ""))
    # An explicit screen in the body wins; otherwise use the caller's live presence.
    screen = body.get("screen") if isinstance(body.get("screen"), dict) else _caller_screen(request)
    try:
        result = answer_question(question, history=history, run_summary=run_summary,
                                 screen=screen)
    except Exception as exc:  # never let a chat turn crash the floor
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **result})


def _caller_screen(request: Request) -> "dict | None":
    """The screen (surface + selection) the calling user is currently on, from presence.

    Lets the assistant resolve 'this'/'here' against what the user is actually looking at
    without threading that state through the request. Best-effort — never raises."""
    user = getattr(getattr(request, "state", None), "user", None)
    if user is None:
        return None
    try:
        return _presence.latest_for(user.uid)
    except Exception:
        return None


@app.get("/api/cockpit/stream")
def cockpit_stream_route(request: Request, message: str, target: str = "omli",
                         history: str = "", web: int = 0) -> StreamingResponse:
    """SSE: one Brain Cockpit turn — llama drafts (RAG), Claude refines + proposes choices.

    The llama draft runs against the newest baked ``omli-llama:*`` tag (falling back to the
    base llama); Claude runs headless in the resolved project's dir (never a client path).
    Each phase is flushed as it lands so the brain screen can animate the two characters.
    The caller's current screen (from presence) grounds 'this'/'here' references.
    ``web=1`` (the cockpit's 🌐 toggle) opts this turn into one internet search whose
    results ground both voices — off by default, local-first.

    A pending session question (the Slack round trip's ``Spec``) rides along on the turn and
    takes the choices surface, so it is answerable here when the Slack window is missed —
    POST ``/api/cockpit/answer``.
    """
    from omli.models.bake import select_model
    from omli.models.ollama import OllamaModel
    from omli.viz.cockpit import cockpit_stream

    msg = (message or "").strip()
    cwd = _project_dir(target) or _REPO
    screen = _caller_screen(request)
    try:
        hist = json.loads(history) if history else None
        if not isinstance(hist, list):
            hist = None
    except Exception:
        hist = None

    def gen():
        if not msg:
            yield _sse("error", {"error": "message required"})
            return
        try:
            model = select_model()
        except Exception:
            model = "llama3.1:8b"
        generate = OllamaModel(model=model).generate
        try:
            for ev in cockpit_stream(msg, history=hist, cwd=cwd, model=model,
                                     generate=generate, screen=screen, web=bool(web),
                                     store=_decisions_store()):
                yield _sse(ev.get("type", "msg"), ev)
        except Exception as exc:  # never let a turn crash the stream
            yield _sse("error", {"error": f"{type(exc).__name__}: {exc}"})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/cockpit/pending")
def cockpit_pending() -> JSONResponse:
    """Session questions still open — the same list the brain turn surfaces.

    Derived from the artifact chain (a round-trip Spec with no DecisionRecord successor), so
    one answered in Slack has already left this list with nothing to synchronize.
    """
    from omli.viz.cockpit import pending_view

    items = pending_view(_decisions_store())
    return JSONResponse({"count": len(items), "pending": items})


@app.post("/api/cockpit/answer")
async def cockpit_answer(request: Request) -> JSONResponse:
    """Answer a pending session question from the brain chat.

    Writes the SAME DecisionRecord the Slack drain writes, through the same function and the
    same exact-match mapper — one answer path, two input surfaces. The only differences in the
    chain are the stamped actor and `answered_via`, which is the point of recording them.

    This surface authenticates independently (the viz session), so the Slack reply window is
    not the factor here; the configured owner still has to match, and an unconfigured owner
    fails closed to nobody.
    """
    from omli.comms.policy import answer_owner
    from omli.viz.cockpit import answer_pending

    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    spec_id = str((body or {}).get("spec_id", "")).strip()
    choice = str((body or {}).get("choice", "")).strip()
    if not spec_id or not choice:
        return JSONResponse({"ok": False, "error": "spec_id and choice required"},
                            status_code=400)
    store = _decisions_store()
    try:
        result = answer_pending(store, spec_id, choice,
                               answered_by=user.username, owner=answer_owner())
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not result.recorded:
        # A refusal is a judgement, not a server error: an inexact choice leaves the question
        # standing, exactly as an inexact Slack reply does. 409, and say why — a silent
        # refusal is the failure this feature already learned about the hard way.
        return JSONResponse({"ok": False, "error": result.reason,
                             "decision_id": result.decision_id}, status_code=409)
    _append_activity({"project": "omli", "action": "question_answered", "status": "ok",
                      "detail": f"option {result.index} on {spec_id[:8]} (cockpit)",
                      "ts": _utcnow_iso()}, actor=user.username)
    return JSONResponse({"ok": True, "id": result.decision_id, "index": result.index})


@app.get("/converse")
def converse_page() -> FileResponse:
    """Two-project planning conversation (headless grok sessions, auto-relayed)."""
    return FileResponse(_CONVERSE_PAGE)


@app.get("/api/converse/projects")
def converse_projects() -> JSONResponse:
    """Selectable projects for the conversation: the hub plus every existing project."""
    items = [{"id": "omli", "label": "OMLi (hub)"}]
    for fam in build_family_metrics():
        if fam.get("exists") and fam.get("path"):
            items.append({"id": fam["id"], "label": fam["id"]})
    return JSONResponse({"projects": items})


@app.get("/api/converse/list")
def converse_list() -> JSONResponse:
    """Past conversations (newest first) for the history panel."""
    from omli.converse import list_conversations
    return JSONResponse({"conversations": list_conversations()})


@app.get("/api/converse/stream")
def converse_stream(a: str, b: str, goal: str, rounds: int = 6) -> StreamingResponse:
    """SSE: drive a real back-and-forth between two projects' grok sessions.

    When the run finishes (or errors after at least one turn), the full transcript is
    persisted via omli.converse so it can be reviewed later; the terminal event carries
    the saved ``id`` so the page can link straight to it.
    """
    from omli.converse import ConversationRecord, ConvMessage, save_conversation
    from omli.converse import make_conversation_id
    from omli.viz.converse import converse

    pa, pb = _project_dir(a), _project_dir(b)
    goal = (goal or "").strip()

    def _persist(messages, used_rounds, reason):
        if not messages:
            return None
        created = _utcnow_iso()
        rec = ConversationRecord(
            id=make_conversation_id(a, b, created),
            project_a=a, project_b=b, goal=goal, rounds=used_rounds,
            messages=tuple(messages),
            outcome=messages[-1].text if messages else "",
            stopped_reason=reason, created_at=created,
        )
        try:
            save_conversation(rec)
            return rec.id
        except Exception:
            return None

    def gen():
        if pa is None or pb is None:
            missing = a if pa is None else b
            yield _sse("error", {"error": f"unknown/missing project {missing!r}"})
            return
        if a == b:
            yield _sse("error", {"error": "pick two different projects"})
            return
        if not goal:
            yield _sse("error", {"error": "a goal is required"})
            return
        messages: list[ConvMessage] = []
        used_rounds = rounds
        for ev in converse(a, pa, b, pb, goal, rounds):
            etype = ev.get("type", "msg")
            if etype == "start":
                used_rounds = int(ev.get("rounds", rounds))
            elif etype == "turn":
                messages.append(ConvMessage(
                    turn=int(ev.get("turn", 0)), round=int(ev.get("round", 0)),
                    speaker=str(ev.get("speaker", "")), to=str(ev.get("to", "")),
                    text=str(ev.get("text", "")), ok=bool(ev.get("ok", True))))
            elif etype in ("complete", "error"):
                reason = "complete" if etype == "complete" else "error"
                conv_id = _persist(messages, used_rounds, reason)
                if conv_id:
                    ev = {**ev, "id": conv_id}
            yield _sse(etype, ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/theater")
def theater_page() -> FileResponse:
    """Negotiation theater: two LLM agents negotiate, the Mind mediates, every turn captured."""
    return FileResponse(_THEATER_PAGE)


@app.get("/api/theater/agents")
def theater_agents_route() -> dict:
    """The persona roster the theater UI picks each advocate seat from (id/label/colour)."""
    from omli.viz.theater import _ROSTER
    from omli.theater.agents import load_roster

    roster = load_roster(_ROSTER)
    return {"registry_version": roster.registry_version, "personas": roster.to_view()}


@app.get("/api/theater/projects")
def theater_projects_route() -> JSONResponse:
    """Selectable projects for the theater seats: the hub plus every existing project.

    Picking one binds that seat to the project's agent (it debates grounded in that project's
    own corpus). Same catalog the cross-project conversation uses."""
    items = [{"id": "omli", "label": "OMLi (hub)"}]
    for fam in build_family_metrics():
        if fam.get("exists") and fam.get("path"):
            items.append({"id": fam["id"], "label": fam["id"]})
    return JSONResponse({"projects": items})


@app.get("/api/theater/stream")
def theater_stream_route(goal: str = "", backend: str = "echo",
                         rounds: int = 6, session: str = "live",
                         agent_a: str = "", agent_b: str = "",
                         project_a: str = "", project_b: str = "") -> StreamingResponse:
    """SSE: run one mediated negotiation and stream each turn / mediation / verdict live.

    ``agent_a`` / ``agent_b`` are optional persona ids from the roster — the picked stance is
    composed onto that advocate seat for this run. ``project_a`` / ``project_b`` optionally bind
    a seat to a PROJECT instead: the seat argues as that project's agent, grounded live each turn
    by retrieval over the project's corpus (paths resolved here, never trusted from the client).
    The Mind is never swapped or bound.
    """
    from omli.viz.theater import theater_stream

    dir_a = _project_dir(project_a) if project_a else None
    dir_b = _project_dir(project_b) if project_b else None

    def gen():
        backend_ok = backend if backend in ("echo", "ollama") else "echo"
        for ev in theater_stream(goal, backend=backend_ok, rounds=rounds, session_id=session,
                                 agent_a=agent_a, agent_b=agent_b,
                                 project_a=project_a if dir_a else "",
                                 path_a=str(dir_a) if dir_a else "",
                                 project_b=project_b if dir_b else "",
                                 path_b=str(dir_b) if dir_b else ""):
            yield _sse(ev.get("type", "msg"), ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/theater/methodology")
def theater_methodology_questions() -> JSONResponse:
    """The methodology-debate questions a Method Atlas judgment node can spawn (id/title/node)."""
    from omli.theater.methodology import load_methodology
    try:
        mpack = load_methodology()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    items = [{"id": q.id, "title": q.title, "atlas_node": q.atlas_node,
              "playbook_ref": q.playbook_ref} for q in mpack.questions.values()]
    return JSONResponse({"ok": True, "questions": items})


@app.get("/api/theater/methodology/stream")
def theater_methodology_stream_route(question: str = "", node: str = "",
                                     backend: str = "echo") -> StreamingResponse:
    """SSE: stage a grounded, convergence-gated methodology debate and stream it live.

    Given a methodology ``question`` id OR an Atlas ``node`` id (whose ``meta.debate`` names
    the question), run the two-seat playbook-grounded debate to a verdict. This is the path
    from a Method Atlas judgment node to its debate. The Mind is never swapped or bound.
    """
    from omli.viz.theater import methodology_stream

    def gen():
        backend_ok = backend if backend in ("echo", "ollama") else "echo"
        for ev in methodology_stream(question_id=question, node_id=node, backend=backend_ok):
            yield _sse(ev.get("type", "msg"), ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/converse/continue")
def converse_continue(source: str, rounds: int = 3, guidance: str = "") -> StreamingResponse:
    """SSE: resume a past conversation from where it left off, optionally with guidance.

    Loads the prior transcript, seeds both projects' grok sessions (they resume via
    ``--continue``), and runs ``rounds`` more exchanges. The result is saved as a NEW
    record whose transcript is the prior turns + the new ones (append-only: the source
    conversation is never mutated). ``guidance`` is a human steering note injected into
    the first resumed turn.
    """
    from omli.converse import ConversationRecord, ConvMessage, save_conversation
    from omli.converse import make_conversation_id, load_conversation
    from omli.viz.converse import converse

    guidance = (guidance or "").strip()

    def gen():
        try:
            prior = load_conversation(source)
        except FileNotFoundError:
            yield _sse("error", {"error": f"conversation {source!r} not found"})
            return
        except ValueError as exc:
            yield _sse("error", {"error": str(exc)})
            return
        a, b, goal = prior.project_a, prior.project_b, prior.goal
        pa, pb = _project_dir(a), _project_dir(b)
        if pa is None or pb is None:
            missing = a if pa is None else b
            yield _sse("error", {"error": f"unknown/missing project {missing!r}"})
            return
        prior_msgs = list(prior.messages)
        if not prior_msgs:
            yield _sse("error", {"error": "nothing to continue — prior conversation is empty"})
            return
        seed_last = prior_msgs[-1].text
        prior_rounds = max((m.round for m in prior_msgs), default=0)
        messages: list[ConvMessage] = list(prior_msgs)  # combined transcript for the new record
        used_rounds = rounds

        def _persist(reason):
            created = _utcnow_iso()
            rec = ConversationRecord(
                id=make_conversation_id(a, b, created),
                project_a=a, project_b=b, goal=goal,
                rounds=int(prior.rounds) + used_rounds,
                messages=tuple(messages),
                outcome=messages[-1].text if messages else "",
                stopped_reason=reason, created_at=created,
            )
            try:
                return save_conversation(rec)
            except Exception:
                return None

        for ev in converse(a, pa, b, pb, goal, rounds, seed_last=seed_last,
                           resume=True, guidance=guidance, round_offset=prior_rounds):
            etype = ev.get("type", "msg")
            if etype == "start":
                used_rounds = int(ev.get("rounds", rounds))
            elif etype == "turn":
                messages.append(ConvMessage(
                    turn=int(ev.get("turn", 0)), round=int(ev.get("round", 0)),
                    speaker=str(ev.get("speaker", "")), to=str(ev.get("to", "")),
                    text=str(ev.get("text", "")), ok=bool(ev.get("ok", True))))
            elif etype in ("complete", "error"):
                reason = "complete" if etype == "complete" else "error"
                conv_id = _persist(reason)
                ev = {**ev, "turns": len(messages)}  # report the full thread length
                if conv_id:
                    ev = {**ev, "id": conv_id, "source": source}
            yield _sse(etype, ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Dynamic {conv_id} is declared LAST so it never shadows /api/converse/projects|list|stream.
@app.get("/api/converse/{conv_id}")
def converse_get(conv_id: str) -> JSONResponse:
    """Load one past conversation's full transcript + outcome."""
    from omli.converse import load_conversation
    try:
        rec = load_conversation(conv_id)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "conversation": rec.to_dict()})


@app.get("/api/flow/palette")
def flow_palette() -> JSONResponse:
    return JSONResponse(load_palette())


@app.get("/api/flow/list")
def flow_list() -> JSONResponse:
    return JSONResponse({"flows": list_flows()})


@app.get("/api/flow/{flow_id}")
def flow_get(flow_id: str) -> JSONResponse:
    try:
        graph = load_flow(flow_id)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "flow": graph.to_dict()})


@app.post("/api/flow/save")
async def flow_save(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict) or not body.get("id"):
        return JSONResponse({"ok": False, "error": "flow id required"}, status_code=400)
    try:
        graph = FlowGraph.from_dict(body)
        save_flow(graph)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "id": graph.id})


@app.post("/api/flow/poc/seed")
def flow_poc_seed() -> JSONResponse:
    """Seed the built-in POC flows and generated scripts."""
    from omli.flow.poc import seed_poc_flows

    simple_id, bridge_id = seed_poc_flows()
    return JSONResponse({
        "ok": True,
        "flows": [simple_id, bridge_id],
        "flowboard": "/flowboard",
        "load": f"/api/flow/{simple_id}",
    })


@app.post("/api/flow/poc/run")
def flow_poc_run() -> JSONResponse:
    """Run the simple POC generated script (offline-safe)."""
    from omli.flow.poc import run_simple_poc

    try:
        ctx = run_simple_poc()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "ctx": ctx})


@app.post("/api/flow/codegen")
async def flow_codegen(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    try:
        graph = FlowGraph.from_dict(body)
        python_src = generate_python(graph)
    except FlowCodegenError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "python": python_src, "flow_id": graph.id})


@app.get("/api/artifacts")
def artifacts() -> JSONResponse:
    items = _harness.persisted()
    return JSONResponse({"count": len(items), "artifacts": items})


# -- Human-in-the-loop decision queue -------------------------------------------
# Pending = a Spec with no DecisionRecord successor (a producer deferred to a human).
# A decision is an append-only DecisionRecord successor stamped with the deciding human.
# The dashboard records decisions only; it adopts nothing (no auto-adoption).

def _decisions_store():
    from omli.artifacts import ArtifactStore
    return ArtifactStore.from_log(_REPO / "var" / "artifacts.jsonl")


@app.get("/decisions")
def decisions_page() -> FileResponse:
    """The human-in-the-loop review queue (approve/reject deferred proposals)."""
    return FileResponse(_DECISIONS_PAGE)


@app.get("/api/decisions/pending")
def decisions_pending() -> JSONResponse:
    from omli.viz import decisions as _dec
    items = _dec.pending_view(_decisions_store())
    return JSONResponse({"count": len(items), "pending": items})


@app.get("/api/decisions/history")
def decisions_history() -> JSONResponse:
    from omli.viz import decisions as _dec
    items = _dec.history_view(_decisions_store())
    return JSONResponse({"count": len(items), "history": items})


@app.post("/api/decisions/decide")
async def decisions_decide(request: Request) -> JSONResponse:
    """Record a human call on a pending proposal — append-only, stamped with the user."""
    from omli.viz import decisions as _dec
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    spec_id = str((body or {}).get("spec_id", "")).strip()
    decision = str((body or {}).get("decision", "")).strip()
    rationale = str((body or {}).get("rationale", "")).strip()
    if not spec_id or not decision:
        return JSONResponse({"ok": False, "error": "spec_id and decision required"},
                            status_code=400)
    store = _decisions_store()
    try:
        rec = _dec.record_decision(store, spec_id, decision=decision,
                                   decided_by=user.username, rationale=rationale)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _append_activity({"project": "omli", "action": "decision_recorded", "status": "ok",
                      "detail": f"{decision} proposal {spec_id[:8]}", "ts": _utcnow_iso()},
                     actor=user.username)
    return JSONResponse({"ok": True, "id": rec.id, "decision": decision})


@app.post("/api/decisions/propose")
async def decisions_propose(request: Request) -> JSONResponse:
    """Enqueue a proposal for human review (a deferred Spec). Producers or the planner."""
    from omli.viz import decisions as _dec
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"ok": False, "error": "auth required"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    summary = str((body or {}).get("summary", "")).strip()
    if not summary:
        return JSONResponse({"ok": False, "error": "summary required"}, status_code=400)
    store = _decisions_store()
    kind = (body or {}).get("proposal_kind")
    try:
        if kind == "model_promotion":
            spec = _dec.propose_promotion(
                store,
                model_id=str((body or {}).get("model_id", "")),
                new_status=str((body or {}).get("new_status", "")),
                new_version=str((body or {}).get("new_version", "")),
                summary=summary,
                evidence=(body or {}).get("evidence") or {},
                agent=str((body or {}).get("agent") or "Governance"),
            )
        else:
            spec = _dec.propose_review(
                store, summary=summary,
                agent=str((body or {}).get("agent") or user.username),
                pack_name=str((body or {}).get("pack_name") or "human-review"),
                pack_version=str((body or {}).get("pack_version") or "0.1.0"),
                payload=(body or {}).get("payload") or {},
                proposal_kind=kind,
            )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _append_activity({"project": "omli", "action": "proposal_enqueued", "status": "ok",
                      "detail": summary[:80], "ts": _utcnow_iso()}, actor=user.username)
    return JSONResponse({"ok": True, "id": spec.id})


@app.get("/api/topology")
def topology() -> JSONResponse:
    return JSONResponse(build_topology())


@app.get("/api/status")
def status() -> JSONResponse:
    """The Mind's live operating state (working / awaiting / ready / dormant)."""
    from omli.viz.status import build_status
    return JSONResponse(build_status())


@app.get("/api/hardware")
def hardware() -> JSONResponse:
    """One live hardware sample (CPU / mem / GPU / network / disk) for the HUD.

    Each live poll is also appended to the in-memory history ring buffer, so the
    monitor's historical graphs grow from the same reads without a background daemon.
    """
    from omli.viz.hardware_history import sample_and_record
    return JSONResponse(sample_and_record())


@app.get("/api/hardware/specs")
def hardware_specs() -> JSONResponse:
    """Static machine identity (CPU/GPU model, cores, clock, RAM) — fetched once."""
    from omli.viz.hardware import specs
    return JSONResponse(specs())


@app.get("/api/hardware/history")
def hardware_history(limit: int = 0) -> JSONResponse:
    """Recent hardware samples for the monitor's historical graphs.

    Returns the selectable channel metadata (``fields``) and the buffered ``rows``
    (oldest→newest). ``limit`` keeps only the newest N rows (0 = all buffered).
    """
    from omli.viz.hardware_history import fields, history
    rows = history(limit=limit if limit > 0 else None)
    return JSONResponse({"fields": fields(), "rows": rows})


# Actual count of open persistent SSE HTTP responses — the real browser-socket pressure,
# which (after coalescing) no longer equals the number of channel subscriptions. Maintained
# by the always-on stream generators; one coalesced /api/live connection counts once here
# even though it registers in two subscriber buses.
_open_sse = 0
_open_sse_lock = threading.Lock()


def _sse_conn_delta(delta: int) -> None:
    global _open_sse
    with _open_sse_lock:
        _open_sse = max(0, _open_sse + delta)
        n = _open_sse
    metrics.gauge("sse.open_connections", n)


def _publish_sse_gauges() -> None:
    """Push live SSE metrics into the registry (Serving & viz).

    ``sse.open_connections`` is the honest browser-socket pressure — the count of open
    persistent streams (each is one of the browser's ~6 sockets per host). The per-channel
    ``sse.subscribers.*`` counts are channel *subscriptions*, which diverge from sockets
    after coalescing: one /api/live connection subscribes to two channels over one socket.
    """
    activity = len(_subscribers)
    events = len(_event_subscribers)
    mindmap = len(_mindmap_subscribers)
    presence = len(_presence_subscribers)
    metrics.gauge("sse.subscribers.activity", activity)
    metrics.gauge("sse.subscribers.events", events)
    metrics.gauge("sse.subscribers.mindmap", mindmap)
    metrics.gauge("sse.subscribers.presence", presence)
    metrics.gauge("sse.subscribers.total", activity + events + mindmap + presence)
    with _open_sse_lock:
        metrics.gauge("sse.open_connections", _open_sse)


@app.get("/api/perf")
def perf_snapshot() -> JSONResponse:
    """Full three-layer performance snapshot: host, per-process (by role), subsystems.

    Sync `def` on purpose — psutil + the optional nvidia-smi probe are blocking, so
    Starlette runs this in the threadpool and it never stalls the event loop that serves
    every other page. Also grows the compact history the perf charts replay.
    """
    from omli.viz import perf
    _publish_sse_gauges()
    return JSONResponse(perf.sample_and_record())


@app.get("/api/perf/history")
def perf_history(limit: int = 0) -> JSONResponse:
    """Recent compact perf rows (oldest→newest) for the trend charts."""
    from omli.viz import perf
    return JSONResponse({"rows": perf.history(limit=limit if limit > 0 else None)})


@app.get("/api/perf/orchestration")
def perf_orchestration() -> JSONResponse:
    """Workload orchestration: for each local model, the best execution config for THIS
    host and why — plus the measured gen time from the ledger. Reads the live GPU so the
    plan reflects the card actually present. Best-effort; degrades to an empty plan list.
    """
    from omli.viz import hardware, orchestrate
    gpu_name, vram_gb, free_vram_gb = "", None, None
    try:
        specs = hardware.specs()
        gpu_name = specs.get("gpu_model", "") if isinstance(specs, dict) else ""
        host = hardware.read_hardware()
        gpu = host.get("gpu") if isinstance(host, dict) else None
        if isinstance(gpu, dict) and gpu.get("total_gb"):
            vram_gb = float(gpu["total_gb"])
            # free = total − used: the LIVE headroom the contention overlay needs.
            if gpu.get("used_gb") is not None:
                free_vram_gb = max(0.0, vram_gb - float(gpu["used_gb"]))
    except Exception:
        pass
    return JSONResponse(orchestrate.orchestration(
        gpu_name=gpu_name, vram_gb=vram_gb, free_vram_gb=free_vram_gb))


@app.get("/api/priority")
def priority_get() -> JSONResponse:
    """The hand-picked project priority order (the floor's sparkling priority chain)."""
    from omli.viz.priority import get_priority
    return JSONResponse({"ok": True, "priority": get_priority()})


@app.post("/api/priority")
async def priority_set(request: Request) -> JSONResponse:
    """Persist the project priority order; the autorun orchestrator works these first."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    ids = (body or {}).get("priority", (body or {}).get("ids", []))
    from omli.viz.priority import set_priority
    from omli.viz.disposition import get_disposition, set_disposition
    pinned = set_priority(ids)
    # Priority and disposition are contradictory verbs — a project can't be pinned ("work
    # first") and also muted/deprioritized ("skip" / "work last"). Pinning clears any
    # disposition so the two never fight (previously a pinned+muted project stayed muted
    # under the hood while the sparkle chain still showed it prioritised).
    pset = set(pinned)
    disp = get_disposition()
    if any(x in pset for x in disp["muted"]) or any(x in pset for x in disp["deprioritized"]):
        set_disposition(muted=[x for x in disp["muted"] if x not in pset],
                        deprioritized=[x for x in disp["deprioritized"] if x not in pset])
    return JSONResponse({"ok": True, "priority": pinned})


@app.get("/api/throttle")
def throttle_get() -> JSONResponse:
    """The autorun worker count — how many projects the GO runner works at once (1..8)."""
    from omli.viz.throttle import MAX, MIN, get_throttle
    return JSONResponse({"ok": True, "workers": get_throttle(), "min": MIN, "max": MAX})


@app.post("/api/throttle")
async def throttle_set(request: Request) -> JSONResponse:
    """Set the autorun worker count (clamped 1..8). Human-set resource ceiling; nothing auto-tunes."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    n = (body or {}).get("workers", (body or {}).get("n", 1))
    from omli.viz.throttle import set_throttle
    return JSONResponse({"ok": True, "workers": set_throttle(n)})


@app.get("/api/runmode")
def runmode_get() -> JSONResponse:
    """The autorun run mode — how GO picks work (all / focus / plan / next / sleep)."""
    from omli.viz.runmode import get_run_mode, mode_catalog
    return JSONResponse({"ok": True, "mode": get_run_mode(), "modes": mode_catalog()})


@app.post("/api/runmode")
async def runmode_set(request: Request) -> JSONResponse:
    """Set the autorun run mode. Human-set gear; nothing self-tunes."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    m = (body or {}).get("mode", "")
    from omli.viz.runmode import set_run_mode
    return JSONResponse({"ok": True, "mode": set_run_mode(m)})


@app.get("/api/disposition")
def disposition_get() -> JSONResponse:
    """Which projects are muted (skipped) or deprioritized (worked last) by the autorun."""
    from omli.viz.disposition import get_disposition
    return JSONResponse({"ok": True, **get_disposition()})


@app.post("/api/disposition")
async def disposition_set(request: Request) -> JSONResponse:
    """Persist the muted / deprioritized project lists the autorun orchestrator honors."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    from omli.viz.disposition import set_disposition
    from omli.viz.priority import get_priority, set_priority
    result = set_disposition(muted=body.get("muted"),
                             deprioritized=body.get("deprioritized"))
    # Muting/deprioritizing a project drops it from the priority chain — you can't both
    # "work first" and "skip / work last". Without this the sparkle chain + numbered badge
    # kept showing a project the human had just told the autorun to skip.
    dispositioned = set(result["muted"]) | set(result["deprioritized"])
    pinned = get_priority()
    if any(p in dispositioned for p in pinned):
        set_priority([p for p in pinned if p not in dispositioned])
    return JSONResponse({"ok": True, **result})


@app.get("/api/search")
def search(q: str = "", k: int = 10, project: str | None = None,
           kind: str | None = None) -> JSONResponse:
    """Read-only semantic search over the OMLi vector index (artifacts + lessons + retros).

    A derived projection of the artifact store (Primitive 3) — no mutation, no new state.
    The query embedder must match the one the index was built with (hashing, dim 256).
    """
    from omli.context.composer import hub_root
    from omli.vectors.embedder import make_embedder
    from omli.vectors.index import VectorIndex
    from omli.vectors.indexer import query_index
    q = (q or "").strip()
    if not q:
        return JSONResponse({"ok": True, "query": "", "count": 0, "hits": []})
    idx_path = hub_root() / "var" / "vectors.jsonl"
    if not idx_path.exists():
        return JSONResponse(
            {"ok": False, "error": "no vector index — run `python -m omli.vectors build`"},
            status_code=503)
    index = VectorIndex.load(idx_path)
    embedder = make_embedder("hashing")  # MUST match the index's embedder or scores are garbage
    hits = query_index(index, embedder, q, k=max(1, min(k, 25)),
                       project=project or None, kind=kind or None)
    return JSONResponse({"ok": True, "query": q, "count": len(hits),
                         "hits": [{"artifact_id": h.artifact_id, "kind": h.kind,
                                   "project": h.project, "score": h.score,
                                   "preview": h.preview} for h in hits]})


@app.get("/api/runs")
def runs(limit: int = 8) -> JSONResponse:
    """Recent completed real runs (bridge OutcomeRecords + done/error beacons)."""
    from omli.viz.status import recent_runs
    return JSONResponse({"runs": recent_runs(limit=limit)})


# --- click an icon -> open a local Claude terminal in that project's dir --------
# Safe by construction: the path is resolved ONLY from the registered project list
# (build_family_metrics) or the OMLi hub root — never from a client-supplied path —
# and the server binds to 127.0.0.1. It is still a local-dev convenience that lets a
# browser page spawn a terminal; run the viz server only on a machine you trust.
def _project_dir(target: str) -> Path | None:
    if target in ("omli", "OMLi", "hub", "brain"):
        return _REPO
    for fam in build_family_metrics():
        if fam.get("id") == target and fam.get("path") and Path(fam["path"]).is_dir():
            return Path(fam["path"])
    # Ingest families are keyed by the name at ingestion time; a project renamed in
    # packs/projects.yaml (the phone book, P1) is unknown to them until re-ingested.
    from omli.viz.project import _fallback_path
    p = _fallback_path(target)
    return Path(p) if p else None


# Every terminal the Mind pops open is named for the project it runs in and given a
# stable per-project tab color, so a screenful of Claude sessions stays navigable.
# The color is a pure hash of the project name — same project, same color, no state
# kept anywhere. Each palette entry pairs a Windows Terminal tab color with the
# nearest classic-console `color` code (black background + colored text) for the
# no-wt fallback.
_TAB_PALETTE: list[tuple[str, str]] = [
    ("#61AFEF", "09"),  # blue
    ("#98C379", "0A"),  # green
    ("#56B6C2", "0B"),  # cyan
    ("#E06C75", "0C"),  # red
    ("#C678DD", "0D"),  # magenta
    ("#E5C07B", "0E"),  # yellow
    ("#D19A66", "06"),  # orange
    ("#2AA198", "03"),  # teal
    ("#B48EAD", "05"),  # plum
    ("#7F9F4E", "02"),  # olive
]


def _terminal_identity(path: Path) -> tuple[str, str, str]:
    """(title, wt_tab_color, cmd_color_code) for a terminal opened in `path`.

    The project's directory name is its display identity (it is what the phone book
    maps to). ASCII-only title: the fallback path feeds it through a batch `title`
    line, and the OEM console codepage mangles anything fancier.
    """
    name = path.name or "OMLi"
    hexcolor, cmdcode = _TAB_PALETTE[zlib.crc32(name.lower().encode()) % len(_TAB_PALETTE)]
    return f"OMLi - {name}", hexcolor, cmdcode


def _interactive_engine_default() -> tuple[str, str | None]:
    """(engine, employee_id|None) from packs/engine_policy.yaml for pop-out terminals.

    Falls back to claude on the host when the pack is missing, matching the pack default
    (0.3.0). The fallback deliberately mirrors the pack rather than a different engine: a
    broken pack must not silently move work onto a substrate nobody chose. Callers that
    need a hard refuse use for_surface() themselves.
    """
    try:
        from omli.engines.policy import for_surface
        pol = for_surface("interactive_terminal", _REPO / "packs" / "engine_policy.yaml")
        return pol.engine, (pol.employee if pol.in_lane else None)
    except Exception:
        return "claude", None


def _open_claude_terminal(path: Path, prompt: str = "", resume: str = "",
                          engine: str | None = None) -> bool:
    """Open an interactive agent terminal in `path` (Windows Terminal / cmd).

    Named for historical callers. When ``engine`` is omitted the pick comes from
    ``packs/engine_policy.yaml`` (interactive_terminal → claude as of 2026-08-21).
    ``resume`` is honoured for Claude and Grok (both expose ``--resume <id>``);
    anything else starts fresh.
    """
    title, tab_color, cmd_color = _terminal_identity(path)
    if not engine:
        engine, _employee = _interactive_engine_default()
    # `resume` reopens an existing session. It reaches a command line, so only a
    # plausible session id (hex + dashes) is allowed through — never shell
    # metacharacters. Anything else falls back to a fresh session.
    resume = (resume or "").strip()
    from omli.engines.spec import ENGINES
    if engine not in ENGINES:
        engine = "claude"
    _ok_resume = (
        engine in ("claude", "grok")
        and bool(resume)
        and 8 <= len(resume) <= 64
        and all(c in "0123456789abcdefABCDEF-" for c in resume)
    )
    cli = ENGINES[engine].cli
    tui_flags = " ".join(getattr(ENGINES[engine], "tui_argv", ()) or ())
    if _ok_resume:
        agent_cmd = f"{cli} {tui_flags} --resume {resume}".strip()
    else:
        agent_cmd = f"{cli} {tui_flags}".strip() if tui_flags else cli
    if sys.platform == "darwin":
        # Open Terminal.app in the project dir and start the agent (with optional prompt).
        # The OSC 0 escape names the tab/window; Terminal.app has no tab-color control.
        # shlex.quote keeps a multi-word prompt as one argument (no shell injection);
        # then escape the resulting command for the AppleScript string literal.
        inner = f"printf '\\033]0;{title}\\007'; cd {shlex.quote(str(path))} && {agent_cmd}"
        if prompt:
            inner += f" {shlex.quote(prompt)}"
        ascript_arg = inner.replace("\\", "\\\\").replace('"', '\\"')
        try:
            subprocess.Popen([
                "osascript",
                "-e", f'tell application "Terminal" to do script "{ascript_arg}"',
                "-e", 'tell application "Terminal" to activate',
            ])
            return True
        except Exception:
            return False
    if sys.platform != "win32":
        # Linux fallback could go here; the original dev box is Windows.
        return False
    try:
        # The sprint/task prompt is multi-line and contains double quotes. Putting it
        # directly on a wt.exe / cmd command line corrupts parsing: wt re-tokenizes its
        # tail (ignoring \"-escaping) and a literal newline ends the command, so a
        # fragment of the prompt gets launched as if it were a program — the
        # "0x80070002 / system cannot find the file specified" error. So we never put
        # the prompt on a command line: we write it (collapsed to one line, with any
        # embedded quotes softened) into a tiny throwaway batch file and pass only that
        # short path to the terminal.
        # Naming/coloring splits by host: under Windows Terminal the tab identity is
        # wt's --title/--tabColor args (a batch `title` line would override --title,
        # so the batch stays clean of them); on a bare console it's the `title` and
        # `color` built-ins, run before the agent starts.
        wt = shutil.which("wt") or shutil.which("wt.exe")
        ident = "" if wt else f"title {title}\r\ncolor {cmd_color}\r\n"
        title = f"{title} [{engine}]"
        if prompt:
            import tempfile
            import uuid
            one_line = " ".join(prompt.split()).replace('"', "'")
            bat = Path(tempfile.gettempdir()) / f"omli_term_{uuid.uuid4().hex[:8]}.cmd"
            bat.write_text(f'@echo off\r\n{ident}cd /d "{path}"\r\n{agent_cmd} "{one_line}"\r\n',
                           encoding="utf-8")
            launch = ["cmd", "/k", str(bat)]
        elif ident:
            launch = ["cmd", "/k", f"title {title}& color {cmd_color}& {agent_cmd}"]
        else:
            launch = ["cmd", "/k", agent_cmd]
        # Subscription login only — never a metered API key.
        env = subscription_env()
        # Also strip xAI metered keys when launching grok (subscription OAuth only).
        if engine == "grok":
            env = {**env, "XAI_API_KEY": "", "GROK_API_KEY": ""}
            env.pop("XAI_API_KEY", None)
            env.pop("GROK_API_KEY", None)
        if wt:
            # `-w new` (a global option, so it precedes the new-tab args) forces its own
            # window instead of a tab in whichever window the user's windowingBehavior
            # picks. One window per session is what makes /sessions' focus button able
            # to switch to *this* session: tabs inside a shared window aren't addressable.
            subprocess.Popen([wt, "-w", "new", "--title", title, "--tabColor", tab_color,
                              "-d", str(path), *launch], env=env)
        else:
            subprocess.Popen(launch, cwd=str(path), env=env,
                             creationflags=subprocess.CREATE_NEW_CONSOLE)
        return True
    except Exception:
        return False


# ---- Up-Next pool + live execution -----------------------------------------
def _pool_prompt(item: dict) -> str:
    """A pool card's seeded prompt — see omli.viz.task_prompt, shared with /backlog."""
    from omli.viz.task_prompt import task_prompt
    return task_prompt(item)


@app.post("/api/pool/add")
async def pool_add(request: Request) -> JSONResponse:
    """Add a suggestion card to the Mind's Up-Next pool (scored + queued)."""
    from datetime import datetime, timezone
    from omli.viz import pool
    try:
        card = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(card, dict) or not str(card.get("title", "")).strip():
        return JSONResponse({"ok": False, "error": "title required"}, status_code=400)
    item = pool.add(card, added_at=datetime.now(timezone.utc).isoformat())
    return JSONResponse({"ok": True, "item": item})


@app.get("/api/pool")
def pool_get() -> JSONResponse:
    """The pool, sorted by triage priority, plus the queue-pause flag."""
    from omli.viz import pool
    return JSONResponse({"ok": True, "paused": pool.is_paused(), "items": pool.list_pool()})


@app.post("/api/pool/pause")
async def pool_pause(request: Request) -> JSONResponse:
    from omli.viz import pool
    try:
        body = await request.json()
    except Exception:
        body = {}
    on = bool(body.get("paused", not pool.is_paused())) if isinstance(body, dict) else not pool.is_paused()
    return JSONResponse({"ok": True, "paused": pool.set_paused(on)})


@app.post("/api/pool/{item_id}/remove")
def pool_remove(item_id: str) -> JSONResponse:
    from omli.viz import pool
    return JSONResponse({"ok": pool.remove(item_id)})


@app.post("/api/pool/reorder")
async def pool_reorder(request: Request) -> JSONResponse:
    """Hand-prioritise the Up-Next queue from a drag-and-drop reorder.

    Body: ``{"order": ["u3", "u1", ...]}`` — item ids top-to-bottom (top = next).
    """
    from omli.viz import pool
    try:
        body = await request.json()
    except (ValueError, RuntimeError):
        body = None
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, list):
        return JSONResponse({"ok": False, "error": "order must be a list of ids"},
                            status_code=400)
    items = pool.reorder([str(x) for x in order])
    return JSONResponse({"ok": True, "items": items})


@app.get("/api/pool/run/stream")
async def pool_run_stream(item_id: str = "", model: str = "") -> StreamingResponse:
    """Hand the next pooled task to an interactive Claude terminal — never a headless run.

    OMLi does not execute project work itself: it picks the task (the given one, else the
    top-priority queued one), builds a complete ready-to-run prompt, and streams a
    ``handoff`` event carrying the project + prompt. The floor then opens that project's
    page with its embedded terminal seeded and running, where the work happens on the
    Claude subscription login. The item is marked ``running`` and a beacon is left so
    retrospectives still see the dispatch (an interactive run leaves no other trace).
    """
    from omli.viz import pool
    from omli.viz.sprintlink import (is_sprint_card, materialize_sprint_for_card,
                                     sprint_handoff_prompt)
    item = pool.get(item_id) if item_id else pool.next_queued()

    async def gen():
        if item is None:
            yield _sse("error", {"message": "nothing queued"})
            return
        project = item.get("project", "") or "omli"
        cwd = _project_dir(project) or _REPO
        # A "sprint" card's action is to materialise its sprint on the roadmap (append-only)
        # and work it — fixing the disconnect where adding it to Up-Next never reached the plan.
        if is_sprint_card(item):
            try:
                info = materialize_sprint_for_card(
                    item, project=project, proj_dir=str(cwd), hub=_REPO)
                prompt = sprint_handoff_prompt(
                    project, info["sprint"], info["open_tasks"], goal=info["goal"])
                yield _sse("sprint", {"project": project, "sprint": info["sprint"],
                                      "created": info["created"]})
            except Exception:
                prompt = _pool_prompt(item)  # never let plan-linking break the handoff
        else:
            prompt = _pool_prompt(item)
        pool.set_status(item["id"], "running")
        yield _sse("item", {"id": item["id"], "title": item["title"], "project": project})
        yield _sse("handoff", {"item_id": item["id"], "project": project,
                               "prompt": prompt, "path": str(cwd), "title": item["title"]})
        try:
            _append_activity({
                "project": project,
                "action": "up-next",
                "status": "handoff",
                "detail": item.get("title", "")[:500],
                "title": item.get("title", ""),
                "session_id": None,
                "ts": _utcnow_iso(),
            }, actor="mind")
        except Exception:
            pass
        yield _sse("end", {"session_id": None, "is_error": False, "error": ""})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.get("/api/pool/say/stream")
async def pool_say_stream(text: str, project: str = "omli", session_id: str = "",
                          model: str = "") -> StreamingResponse:
    """Steer the active run: send `text` as a follow-up turn (resumes the session)."""
    from omli.viz import runner
    cwd = _project_dir(project) or _REPO

    async def gen():
        if not text.strip():
            yield _sse("error", {"message": "empty"})
            return
        try:
            async for ev in runner.run_stream(text, cwd, model=model or None,
                                              resume=session_id or None):
                yield _sse(ev.get("type", "msg"), ev)
        except Exception as exc:
            yield _sse("error", {"message": f"{type(exc).__name__}: {exc}"})
        yield _sse("end", {})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.post("/api/shutdown")
async def shutdown() -> JSONResponse:
    """Stop the viz server (the big red button). Exits the process after replying."""
    threading.Timer(0.4, lambda: os._exit(0)).start()
    return JSONResponse({"ok": True, "message": "OMLi Mind server shutting down"})


@app.get("/api/engines")
def engines() -> JSONResponse:
    """The agent CLIs a pop-out terminal can run — read from the engine registry.

    The registry (``omli/engines/spec.py``) is the only place an engine is named, so the
    UI renders one launch button per row instead of hard-coding "claude"/"grok"/"codex":
    adding an engine there makes its button appear. ``default`` is the pack's pick for
    interactive terminals (``packs/engine_policy.yaml``), which is the button the UI
    leads with.
    """
    return JSONResponse(_engine_rows())


@app.post("/api/launch")
async def launch(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    target = (body or {}).get("target", "")
    # The prompt reaches the shell via a temp .cmd file, not argv, so cmd.exe's 8191-char
    # argv cap is not the binding constraint — 500 truncated real seeded tasks mid-task.
    prompt = str((body or {}).get("prompt", "") or "")[:8000]
    # An explicitly requested engine is validated here and REFUSED if unknown, rather
    # than left to the launcher's silent fall back to the pack default: a button that
    # says grok must open grok or say why, never quietly open something else.
    engine = str((body or {}).get("engine", "") or "").strip() or None
    if engine is not None:
        from omli.engines.spec import ENGINES
        if engine not in ENGINES:
            return JSONResponse(
                {"ok": False, "error": f"unknown engine {engine!r}; "
                                       f"known: {sorted(ENGINES)}"},
                status_code=400)
    path = _project_dir(target)
    if path is None:
        return JSONResponse({"ok": False, "error": f"unknown/missing project {target!r}"},
                            status_code=404)
    ok = _open_claude_terminal(path, prompt, engine=engine)
    return JSONResponse({"ok": ok, "target": target, "path": str(path), "prompt": prompt,
                         "engine": engine or _interactive_engine_default()[0]})


def _ws_authenticated(ws: WebSocket) -> bool:
    """Gate a WebSocket the same way `_auth_gate` gates HTTP (which skips WS).

    A logged-in session cookie is required, unless OMLI_NO_AUTH is set. Loopback alone is
    NOT enough: this opens a real shell, so it rides the same identity as the rest of the
    Mind.
    """
    if _auth_disabled():
        return True
    from omli.identity import auth as _auth, sessions as _sessions
    payload = _sessions.verify(ws.cookies.get(_sessions.COOKIE_NAME, ""))
    if not payload:
        return False
    user = _auth.USERS.by_uid(str(payload.get("uid", "")))
    return bool(user and not user.disabled)


@app.websocket("/api/term")
async def term_ws(ws: WebSocket) -> None:
    """Relay an interactive engine PTY (in a project's dir) to an in-page xterm terminal.

    Default engine comes from ``packs/engine_policy.yaml`` (interactive_terminal → claude
    on the host as of 2026-08-21). Query params: ``project``, optional ``prompt``, optional
    ``engine`` / ``employee`` overrides. Subscription login only.
    """
    if not _ws_authenticated(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    from omli.viz.pty_term import PtyUnavailable, spawn_engine

    project = ws.query_params.get("project", "") or ""
    prompt = ws.query_params.get("prompt", "") or ""
    # Default from the POLICY PACK, not a literal: packs/engine_policy.yaml owns which
    # engine drives interactive_terminal and whether it runs in a lane (Primitive 1).
    engine = (ws.query_params.get("engine", "") or "").strip()
    employee_name = (ws.query_params.get("employee", "") or "").strip()
    if not engine and not employee_name:
        try:
            from omli.engines.policy import for_surface
            pol = for_surface("interactive_terminal", _REPO / "packs" / "engine_policy.yaml")
            engine = pol.engine
            if pol.in_lane and pol.employee:
                employee_name = pol.employee
        except Exception as exc:
            await ws.send_json({"t": "error", "message": f"engine policy unusable: {exc}"})
            await ws.close()
            return
    engine = engine or "claude"
    lane = None
    if employee_name:
        try:
            from omli.employees import load_roster
            from omli.isolation.resolve import resolve_lane
            roster = load_roster()
            emp = roster.get(employee_name) or next(
                (e for e in roster.values() if e.name == employee_name), None)
            if emp is None:
                await ws.send_json({
                    "t": "error",
                    "message": f"no employee {employee_name!r} on the roster; "
                               f"known: {sorted(roster)}",
                })
                await ws.close()
                return
            engine = emp.engine
            lane = resolve_lane(emp.name)
        except Exception as exc:
            await ws.send_json({
                "t": "error",
                "message": f"could not place {employee_name!r}: {exc}",
            })
            await ws.close()
            return
    try:
        rows = int(ws.query_params.get("rows", "30"))
        cols = int(ws.query_params.get("cols", "100"))
    except ValueError:
        rows, cols = 30, 100
    cwd = _project_dir(project) or _REPO

    try:
        session = spawn_engine(engine, cwd, prompt, lane=lane, rows=rows, cols=cols)
    except PtyUnavailable as exc:
        await ws.send_json({"t": "error", "message": str(exc)})
        await ws.close()
        return

    await ws.send_json({
        "t": "ready",
        "cwd": str(cwd),
        "project": project,
        "engine": engine,
        "employee": employee_name or None,
        "lane": getattr(lane, "lane_id", None),
        "distro": getattr(getattr(lane, "distro", None), "name", None),
        "seeded": bool(prompt.strip()),
    })
    loop = asyncio.get_event_loop()
    stop = asyncio.Event()

    # OMLi branding: swap Claude Code's startup pixel-logo for an OMLi wordmark before the
    # bytes reach the browser xterm. None when disabled (packs/term_branding.yaml) → no-op.
    from omli.viz.term_branding import make_brand_filter
    brand = make_brand_filter()

    async def pty_to_ws() -> None:
        while not stop.is_set():
            data = await loop.run_in_executor(None, session.read)
            if not data:
                if brand:
                    tail = brand.flush()
                    if tail:
                        try:
                            await ws.send_json({"t": "out", "d": tail})
                        except Exception:
                            pass
                break
            if brand:
                data = brand.feed(data)
                if not data:
                    continue
            try:
                await ws.send_json({"t": "out", "d": data})
            except Exception:
                break
        stop.set()

    async def ws_to_pty() -> None:
        while not stop.is_set():
            try:
                msg = await ws.receive_json()
            except (WebSocketDisconnect, RuntimeError, ValueError):
                break
            except Exception:
                break
            kind = msg.get("t") if isinstance(msg, dict) else None
            if kind == "in":
                session.write(str(msg.get("d", "")))
            elif kind == "resize":
                session.resize(msg.get("rows", rows), msg.get("cols", cols))
        stop.set()

    reader = asyncio.ensure_future(pty_to_ws())
    writer = asyncio.ensure_future(ws_to_pty())
    try:
        await asyncio.wait({reader, writer}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        session.close()
        for t in (reader, writer):
            t.cancel()
        try:
            await ws.send_json({"t": "exit"})
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass


@app.post("/api/claude")
async def claude_ask(request: Request) -> JSONResponse:
    """Run a one-shot headless Claude (`claude -p`) in a project's dir and return the text.

    Same safety model as /api/launch: the cwd is resolved ONLY from the registered project
    list (never a client path), the prompt is passed as an argv element (no shell
    interpolation), and the server binds 127.0.0.1. It still runs the Claude CLI on this
    machine on request — only run the viz server somewhere you trust.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    target = (body or {}).get("target", "")
    prompt = str((body or {}).get("prompt", "") or "").strip()[:4000]
    if not prompt:
        return JSONResponse({"ok": False, "error": "empty prompt"}, status_code=400)
    path = _project_dir(target)
    if path is None:
        return JSONResponse({"ok": False, "error": f"unknown/missing project {target!r}"},
                            status_code=404)

    # GFS-4: one-shot ask uses packs/engine_policy.yaml headless_turn (default claude),
    # not a hard-coded claude_cli. Metered keys still stripped inside run_engine.
    # to_thread: the spawn blocks for up to `timeout` seconds — off the event loop.
    from omli.engines.run import run_headless_turn

    ok, reason = await asyncio.to_thread(run_headless_turn, prompt, path, timeout=240)
    return JSONResponse({"ok": ok, "target": target,
                         "output": reason[:20000],
                         "error": None if ok else reason[:2000]})


@app.get("/api/families")
def families(refresh: bool = False) -> JSONResponse:
    return JSONResponse({"families": families_with_health(refresh=refresh)})


@app.get("/api/commits")
def commits(limit: int = 40, per_project: int = 6) -> JSONResponse:
    return JSONResponse(recent_commits(limit=limit, per_project=per_project))


def _git_commit_project(path: Path, message: str) -> dict:
    """Stage everything and commit in `path`. Returns a JSON-safe result dict.

    Safe by construction: `path` is a resolved registry dir (never a client path) and
    every git arg is an argv element (no shell). A clean tree is reported, not an error.
    """
    if not (path / ".git").is_dir():
        return {"ok": False, "error": "not a git repository"}
    try:
        dirty = subprocess.run(["git", "-C", str(path), "status", "--porcelain"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20)
        if not (dirty.stdout or "").strip():
            return {"ok": True, "committed": False, "detail": "nothing to commit"}
        add = subprocess.run(["git", "-C", str(path), "add", "-A"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=30)
        if add.returncode != 0:
            return {"ok": False, "error": (add.stderr or "git add failed").strip()[:500]}
        cm = subprocess.run(["git", "-C", str(path), "commit", "-m", message],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=30)
        if cm.returncode != 0:
            return {"ok": False,
                    "error": (cm.stderr or cm.stdout or "git commit failed").strip()[:500]}
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=15)
        return {"ok": True, "committed": True,
                "hash": (head.stdout or "").strip(),
                "detail": (cm.stdout or "").strip()[:500]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@app.post("/api/git/commit")
async def git_commit(request: Request) -> JSONResponse:
    """Commit a project's working tree from the main screen.

    Same safety model as /api/launch: the dir is resolved ONLY from the registered
    project list (never a client path). Stages all changes and commits with the given
    message. A clean tree is a no-op success, not an error.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    target = (body or {}).get("target", "")
    message = str((body or {}).get("message", "") or "").strip()[:500]
    if not message:
        message = "chore: commit working changes via OMLi Mind"
    path = _project_dir(target)
    if path is None:
        return JSONResponse({"ok": False, "error": f"unknown/missing project {target!r}"},
                            status_code=404)
    result = _git_commit_project(path, message)
    result["target"] = target
    # Beacon it so the run shows on the floor and retros can see hand-commits too.
    try:
        _append_activity({
            "project": target, "action": "commit",
            "status": "done" if result.get("ok") else "error",
            "detail": (result.get("detail") or result.get("error") or "")[:300],
            "ts": _utcnow_iso(),
        }, actor="mind")
    except Exception:
        pass
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.post("/api/activity")
async def post_activity(request: Request) -> JSONResponse:
    """Receive a beacon from any project, persist it, and broadcast to the Mind live."""
    try:
        rec = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(rec, dict):
        return JSONResponse({"ok": False, "error": "expected object"}, status_code=400)
    # Attribute browser-driven beacons to the signed-in user; autonomous project
    # beacons (loopback, no session) keep whatever actor/project they supplied.
    user = getattr(request.state, "user", None)
    _append_activity(rec, actor=user.username if user else None)
    for q in list(_subscribers):
        try:
            q.put_nowait(rec)
        except Exception:
            pass
    return JSONResponse({"ok": True})


@app.get("/api/activity/board")
def activity_board() -> JSONResponse:
    """The Live-Ops board: executing/editing lanes, metrics tiles, per-project sparklines."""
    from omli.viz.activity_board import build_board
    return JSONResponse(build_board())


@app.get("/api/activity/recent")
def activity_recent(project: str = "", n: int = 60) -> JSONResponse:
    """Recent activity records for the live project monitor (oldest→newest).

    Scans a generous tail of the activity log and, when ``project`` is given, filters to
    that project. Powers the per-project system-monitor graph in the detail panel.
    """
    n = max(1, min(300, int(n)))
    recs = _recent_activity(1500)
    if project:
        recs = [r for r in recs if str(r.get("project", "")) == project]
    return JSONResponse({"project": project, "activity": recs[-n:]})


@app.get("/api/activity/stream")
async def activity_stream(request: Request) -> StreamingResponse:
    q: asyncio.Queue = asyncio.Queue()
    _subscribers.add(q)

    async def gen():
        _sse_conn_delta(1)
        try:
            for rec in _recent_activity(20):
                yield _sse("activity", rec)
            while True:
                if await request.is_disconnected():
                    break
                try:
                    rec = await asyncio.wait_for(q.get(), timeout=15)
                    yield _sse("activity", rec)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _subscribers.discard(q)
            _sse_conn_delta(-1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Per-trace pairing: a post_gate carries the token counts, the following wrote names the
# chain step they belong to. We buffer the tokens and bank them when the step is known.
#
# Bounded on purpose. A trace whose post_gate is never followed by a terminal event
# (crash, dropped forward, abandoned run) would otherwise sit here forever, and its
# tokens would never be banked — a silent undercount that also grows without limit.
# When the cap is hit the oldest entry is evicted AND banked as `abandoned`, so the
# tokens stay in the ledger and the eviction is visible rather than silent.
_TOK_PENDING_MAX = 512
_tok_pending: "OrderedDict[str, dict]" = OrderedDict()

#: Terminal events that close a trace, mapped to the step they bank under. Gate
#: rejections and transport failures are DIFFERENT facts: the post-gate rejection
#: rate is the evidence that an LLM is never the last decision-maker (Primitive 2),
#: and folding a model timeout into it makes that rate unreadable.
_TOK_TERMINAL_STEPS = {"blocked_post": "blocked_post", "model_error": "model_error"}


def _bank_pending(trace: str, step: str, pending: "dict | None" = None) -> None:
    from omli.viz.usage import record_usage
    p = pending if pending is not None else _tok_pending.pop(trace, None)
    if not p:
        return
    record_usage(project=p["project"], model=p["model"], step=step,
                 in_tok=p["in"], out_tok=p["out"], simulated=p.get("simulated"),
                 ms=p.get("ms"))


def _account_tokens(rec: dict) -> None:
    name = rec.get("name")
    trace = rec.get("trace") or "_"
    payload = rec.get("payload") or {}
    if name == "post_gate" and (payload.get("in_tok") or payload.get("out_tok")):
        while len(_tok_pending) >= _TOK_PENDING_MAX:
            old_trace, old = _tok_pending.popitem(last=False)
            _bank_pending(old_trace, "abandoned", pending=old)
        _tok_pending[trace] = {
            "in": payload.get("in_tok", 0), "out": payload.get("out_tok", 0),
            "model": rec.get("model") or payload.get("model"),
            "project": rec.get("project"),
            # The emitter knows whether this was real inference; core must not
            # infer it from the model id (Primitive 1).
            "simulated": rec.get("simulated", payload.get("simulated")),
            "ms": payload.get("ms") or payload.get("invoke_ms") or rec.get("ms"),
        }
    elif name == "wrote":
        _bank_pending(trace, rec.get("kind") or payload.get("kind"))
    elif name in _TOK_TERMINAL_STEPS:
        _bank_pending(trace, _TOK_TERMINAL_STEPS[name])


@app.post("/api/event")
async def post_event(request: Request) -> JSONResponse:
    """Receive one forwarded bridge pipeline event and broadcast it to the Mind live."""
    try:
        rec = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(rec, dict) or not rec.get("name"):
        return JSONResponse({"ok": False, "error": "expected event object"}, status_code=400)
    try:
        _account_tokens(rec)
    except Exception:
        pass
    _event_ring.append(rec)
    for q in list(_event_subscribers):
        try:
            q.put_nowait(rec)
        except Exception:
            pass
    return JSONResponse({"ok": True})


@app.get("/api/usage")
def usage() -> JSONResponse:
    """Token-usage metrics for the gas-pump meter (totals, by dimension, trends)."""
    from omli.viz.usage import build_usage
    return JSONResponse(build_usage())


@app.get("/api/events/stream")
async def events_stream(request: Request) -> StreamingResponse:
    """SSE of real bridge pipeline events, so the core agent nodes animate on live traffic."""
    q: asyncio.Queue = asyncio.Queue()
    _event_subscribers.add(q)

    async def gen():
        _sse_conn_delta(1)
        try:
            # Replay recent pipeline events so a page opened between runs still shows
            # what the pipeline last did, instead of zeros until the next live run.
            for rec in list(_event_ring):
                yield _sse("pipeline", rec)
            while True:
                if await request.is_disconnected():
                    break
                try:
                    rec = await asyncio.wait_for(q.get(), timeout=15)
                    yield _sse("pipeline", rec)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _event_subscribers.discard(q)
            _sse_conn_delta(-1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Which module-level bus each coalescable channel fans out from, and the SSE `event:` name
# it is delivered under (kept identical to the standalone streams so client listeners are
# unchanged — only the number of open connections drops).
_LIVE_CHANNELS = {
    "activity": (_subscribers, "activity"),
    "events": (_event_subscribers, "pipeline"),
}


@app.get("/api/live")
async def live_stream(request: Request, channels: str = "activity,events") -> StreamingResponse:
    """One multiplexed SSE carrying several channels, so a page holds ONE socket, not many.

    A browser allows only ~6 connections per host over HTTP/1.1; the always-on activity and
    pipeline streams used to burn one each, so a couple of open tabs exhausted the pool and
    later requests just spun. This coalesces them: each requested channel is tagged with its
    own `event:` name (``activity`` / ``pipeline``), exactly as the standalone streams emit,
    so existing ``addEventListener`` handlers work verbatim on the single connection.
    """
    wanted = [c.strip() for c in channels.split(",") if c.strip() in _LIVE_CHANNELS]
    out: asyncio.Queue = asyncio.Queue()
    queues: list[tuple[set, asyncio.Queue]] = []
    forwarders: list[asyncio.Task] = []

    async def _forward(evname: str, q: asyncio.Queue) -> None:
        while True:
            rec = await q.get()
            await out.put((evname, rec))

    for ch in wanted:
        bus, evname = _LIVE_CHANNELS[ch]
        q: asyncio.Queue = asyncio.Queue()
        bus.add(q)
        queues.append((bus, q))
        forwarders.append(asyncio.ensure_future(_forward(evname, q)))

    async def gen():
        _sse_conn_delta(1)
        try:
            # Replay recent activity on connect, matching the standalone activity stream so
            # the floor still populates immediately after the coalesce.
            if "activity" in wanted:
                for rec in _recent_activity(20):
                    yield _sse("activity", rec)
            if "events" in wanted:
                for rec in list(_event_ring):
                    yield _sse("pipeline", rec)
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evname, rec = await asyncio.wait_for(out.get(), timeout=15)
                    yield _sse(evname, rec)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            for task in forwarders:
                task.cancel()
            for bus, q in queues:
                bus.discard(q)
            _sse_conn_delta(-1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _project_rank() -> dict[str, float]:
    """Score each project for the autonomous "nonstop" order: recency, then priority.

    Recency = 30-day activity (`uses`) normalised 0..1 and weighted to dominate;
    priority = open roadmap work (100 − completion%) breaks ties so a stale-but-
    unfinished project still surfaces. Best-effort: any missing signal degrades to a
    neutral score rather than failing the run.
    """
    rank: dict[str, float] = {}
    try:
        fams = families_with_health()
    except Exception:
        return rank
    uses = [float(f.get("uses") or 0) for f in fams]
    umax = max(uses) if uses else 0.0
    for f in fams:
        pid = f.get("id")
        if not pid:
            continue
        recency = (float(f.get("uses") or 0) / umax) if umax else 0.0
        comp = f.get("completion")
        priority = ((100.0 - float(comp)) / 100.0) if isinstance(comp, (int, float)) else 0.5
        rank[pid] = recency * 10.0 + priority
    return rank


@app.get("/api/run")
def run(project: str | None = None) -> JSONResponse:
    rank = None if project else _project_rank()
    events = _harness.compute_events(project=project, rank=rank)
    return JSONResponse({"summary": _harness.summary(events), "events": events})


@app.get("/api/stream")
async def stream(request: Request, delay: float = 0.12,
                 project: str | None = None) -> StreamingResponse:
    rank = None if project else _project_rank()
    events = _harness.compute_events(project=project, rank=rank)
    summary = _harness.summary(events)

    async def gen():
        # announce the run so the GUI can reset its floor
        yield _sse("run_start", {"summary": summary})
        for e in events:
            if await request.is_disconnected():
                break
            yield _sse("event", e)
            await asyncio.sleep(max(0.0, delay))
        yield _sse("run_complete", {"summary": summary})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _port_in_use(host: str, port: int) -> bool:
    """True if something is already accepting TCP connections on host:port."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((host, port)) == 0


def _pids_on_port(port: int) -> list[int]:
    """Best-effort PIDs listening on `port` (localhost dev convenience only)."""
    pids: set[int] = set()
    try:
        if sys.platform == "win32":
            out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True).stdout
            for line in out.splitlines():
                parts = line.split()
                if (len(parts) >= 5 and parts[0].upper().startswith("TCP")
                        and parts[1].endswith(f":{port}") and parts[3].upper() == "LISTENING"):
                    pids.add(int(parts[4]))
        else:
            out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                                 capture_output=True, text=True).stdout
            pids.update(int(x) for x in out.split())
    except Exception:
        pass
    return list(pids)


def _reclaim_port(host: str, port: int, *, timeout_s: float = 4.0) -> bool:
    """Stop whatever is listening on `port`, then wait for it to free. Localhost only."""
    import signal
    import time
    for pid in _pids_on_port(port):
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _port_in_use(host, port):
            return True
        time.sleep(0.2)
    return not _port_in_use(host, port)


def main() -> None:
    """Launch the Control Room.

    Fails loud if a server already holds the port — so you never silently talk to
    a stale instance running older code (the failure mode where a fresh launch
    can't bind, exits, and the old process keeps serving). Pass --reclaim to stop
    that instance and restart in place, or --port to pick another port.
    """
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(prog="omli.viz",
                                     description="OMLi Mind / Warehouse Control Room")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("OMLI_PORT", "8077")))
    parser.add_argument("--reclaim", action="store_true",
                        help="if the port is busy, stop the existing server and take it over")
    args = parser.parse_args()

    if _port_in_use(args.host, args.port):
        if not args.reclaim:
            print(f"A server is already running on http://{args.host}:{args.port}/ "
                  "- it may be serving OLDER code.")
            print("  Stop it first, or re-run with --reclaim to restart in place "
                  "(or --port N for a different port).")
            raise SystemExit(1)
        print(f"Reclaiming http://{args.host}:{args.port}/ from the existing server ...")
        if not _reclaim_port(args.host, args.port):
            print(f"  Could not free port {args.port}; stop the existing server manually.")
            raise SystemExit(1)

    # Publish the actual bound port so in-process emitters (watcher, beacons, forwarder)
    # all target THIS server regardless of which port was chosen — the port fix.
    os.environ["OMLI_PORT"] = str(args.port)

    print(f"OMLi Warehouse Control Room  ->  http://{args.host}:{args.port}/")
    if _auth_disabled():
        print("  !! OMLI_NO_AUTH is set — the sign-in gate is DISABLED "
              "(running as local admin). Unset it to restore login.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


@app.on_event("startup")
def _seed_first_admin() -> None:
    """If no users exist yet, seed an admin from OMLI_ADMIN_USER / OMLI_ADMIN_PASS.

    A convenience for first boot; the supported path is `python -m omli.identity
    create-admin`. Does nothing once any user exists.
    """
    try:
        from omli.identity import auth as _auth
        user = os.environ.get("OMLI_ADMIN_USER")
        pw = os.environ.get("OMLI_ADMIN_PASS")
        if user and pw and _auth.USERS.is_empty():
            _auth.USERS.create_user(user, pw, role="admin")
            print(f"Seeded first admin {user!r} from environment.")
    except Exception:
        pass


@app.on_event("startup")
def _start_runtime_log() -> None:
    """Durable 1 Hz heartbeat + access log -> var/runtime/YYYY-MM-DD.jsonl.

    Guarantees something is written every second the server is up, so uptime and load
    are reconstructable after the fact (the logdb ingests these files like any log).
    OMLI_RUNTIME_LOG_INTERVAL overrides the cadence; 0 disables.
    """
    try:
        interval = float(os.environ.get("OMLI_RUNTIME_LOG_INTERVAL", "1.0"))
        if interval > 0:
            start_runtime_logger(_REPO / "var" / "runtime", interval_s=interval)
    except Exception:
        pass
    # Durable event sink: every gate/model/chain event emitted while the server runs
    # (autorun, pool runs, bridge) lands in var/events/ for the logdb + training corpus.
    try:
        from omli.events import sink
        sink.enable(_REPO / "var" / "events")
    except Exception:
        pass


@app.on_event("shutdown")
def _stop_runtime_log() -> None:
    rt = get_runtime_logger()
    if rt is not None:
        rt.stop()


@app.on_event("startup")
def _start_log_collector() -> None:
    """Continuously ingest var/ logs into var/logdb.sqlite while the server runs.

    Keeps 'all logs are collected' true without anyone running the CLI; the status page
    is never more than one interval behind. OMLI_LOG_COLLECT_INTERVAL overrides the
    cadence (seconds); 0 disables.
    """
    try:
        from omli.logdb.collector import start_collector
        interval = float(os.environ.get("OMLI_LOG_COLLECT_INTERVAL", "60"))
        if interval > 0:
            start_collector(_REPO / "var", _REPO / "var" / "logdb.sqlite",
                            interval_s=interval)
    except Exception:
        pass


@app.on_event("startup")
def _start_activity_watcher() -> None:
    """Begin watching project git activity so real work shows on the floor (no project code)."""
    try:
        from omli.viz.watcher import start
        start()
    except Exception:
        pass


if __name__ == "__main__":
    main()
