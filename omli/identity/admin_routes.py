"""Admin API — user management as appended events + a read-only audit view.

Mounted at ``/api/admin`` and guarded twice: the server gate middleware blocks
non-admins, and every handler also depends on ``require_admin`` (defense in depth +
a typed acting admin for attribution). Every mutation is an appended event in the
user log — there is no destructive delete; "remove a user" is a ``disabled`` event.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from omli.identity import auth
from omli.identity.store import User

router = APIRouter(prefix="/api/admin", tags=["admin"])

# password material the audit view must never echo back
_SECRET_KEYS = ("salt", "hash")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit(action: str, detail: str, actor: str) -> None:
    """Record an admin action on the live activity feed (best-effort)."""
    try:
        from omli.viz import server
        server._append_activity({"project": "omli", "action": action, "status": "ok",
                                 "detail": detail, "ts": _now(), "actor": actor})
    except Exception:
        pass


@router.get("/users")
def list_users(admin: User = Depends(auth.require_admin)) -> JSONResponse:
    return JSONResponse({"ok": True, "users": [u.public() for u in auth.USERS.all()]})


@router.post("/users")
async def create_user(request: Request, admin: User = Depends(auth.require_admin)) -> JSONResponse:
    body = await request.json()
    username = str((body or {}).get("username", "")).strip()
    password = str((body or {}).get("password", ""))
    role = str((body or {}).get("role", "member"))
    if not username or not password:
        return JSONResponse({"ok": False, "error": "username and password required"}, 400)
    try:
        user = auth.USERS.create_user(username, password, role=role)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _audit("user_created", f"{admin.username} created {user.username} ({user.role})", admin.username)
    return JSONResponse({"ok": True, "user": user.public()})


@router.post("/users/{uid}/role")
async def set_role(uid: str, request: Request,
                   admin: User = Depends(auth.require_admin)) -> JSONResponse:
    role = str((await request.json() or {}).get("role", ""))
    try:
        user = auth.USERS.change_role(uid, role, by=admin.uid)
    except KeyError:
        return JSONResponse({"ok": False, "error": "unknown user"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    _audit("role_changed", f"{admin.username} set {user.username} -> {user.role}", admin.username)
    return JSONResponse({"ok": True, "user": user.public()})


@router.post("/users/{uid}/disable")
def disable_user(uid: str, request: Request,
                 admin: User = Depends(auth.require_admin)) -> JSONResponse:
    if uid == admin.uid:
        return JSONResponse({"ok": False, "error": "cannot disable yourself"}, status_code=400)
    try:
        user = auth.USERS.disable(uid, by=admin.uid)
    except KeyError:
        return JSONResponse({"ok": False, "error": "unknown user"}, status_code=404)
    _audit("user_disabled", f"{admin.username} disabled {user.username}", admin.username)
    return JSONResponse({"ok": True, "user": user.public()})


@router.post("/users/{uid}/password")
async def reset_password(uid: str, request: Request,
                         admin: User = Depends(auth.require_admin)) -> JSONResponse:
    password = str((await request.json() or {}).get("password", ""))
    if not password:
        return JSONResponse({"ok": False, "error": "password required"}, status_code=400)
    try:
        user = auth.USERS.set_password(uid, password)
    except KeyError:
        return JSONResponse({"ok": False, "error": "unknown user"}, status_code=404)
    _audit("password_reset", f"{admin.username} reset password for {user.username}", admin.username)
    return JSONResponse({"ok": True, "user": user.public()})


@router.get("/audit")
def audit(admin: User = Depends(auth.require_admin), activity: int = 50) -> JSONResponse:
    """Identity event log (secrets stripped) plus recent activity for the admin feed."""
    events = []
    for ev in auth.USERS.events():
        events.append({k: v for k, v in ev.items() if k not in _SECRET_KEYS})
    recent: list = []
    try:
        from omli.viz import server
        recent = server._recent_activity(activity)
    except Exception:
        pass
    return JSONResponse({"ok": True, "user_events": events, "activity": recent})
