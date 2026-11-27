"""Authentication helpers — the deterministic access PRE-GATE (primitive 2).

Access is decided by pure rule-based logic over the signed cookie and the folded
user store; no model is ever consulted. ``USERS`` is a process-wide singleton (the
same pattern as ``_harness`` in the server). Because the user is re-looked-up on
every request, disabling an account takes effect immediately despite stateless
cookies.
"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request

from omli.identity import sessions
from omli.identity.store import User, UserStore

# One process-wide identity store, loaded from var/users.jsonl at import.
USERS = UserStore()


def current_user(request: Request) -> Optional[User]:
    """The authenticated user for this request, or None. Drops disabled accounts."""
    token = request.cookies.get(sessions.COOKIE_NAME, "")
    payload = sessions.verify(token)
    if not payload:
        return None
    user = USERS.by_uid(str(payload.get("uid", "")))
    if user is None or user.disabled:
        return None
    return user


def require_user(request: Request) -> User:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="auth required")
    return user


def require_admin(request: Request) -> User:
    user = require_user(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="admin only")
    return user
