"""Stateless signed-cookie sessions — HMAC-SHA256 over a tiny JSON payload.

A session is ``base64url({"uid","exp"}) + "." + hmac_sha256_hex(secret, payload)``.
There is deliberately no server-side session table to mutate: the cookie carries
its own proof. Revocation still works because the auth layer re-looks-up the user
on every request and drops disabled accounts (see ``omli.identity.auth``).

The signing secret is generated once and persisted to ``var/session_secret``;
deleting/rotating that file invalidates every outstanding session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Optional

COOKIE_NAME = "omli_session"
DEFAULT_TTL_S = 14 * 24 * 3600  # two weeks

_REPO = Path(__file__).resolve().parents[2]
_SECRET_PATH = _REPO / "var" / "session_secret"
_secret_cache: Optional[bytes] = None


def _secret() -> bytes:
    """Load the signing secret, generating + persisting one on first use."""
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    env = os.environ.get("OMLI_SESSION_SECRET")
    if env:
        _secret_cache = env.encode("utf-8")
        return _secret_cache
    try:
        if _SECRET_PATH.exists():
            raw = _SECRET_PATH.read_text(encoding="utf-8").strip()
            if raw:
                _secret_cache = bytes.fromhex(raw)
                return _secret_cache
    except Exception:
        pass
    sec = secrets.token_bytes(32)
    try:
        _SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SECRET_PATH.write_text(sec.hex(), encoding="utf-8")
        try:
            os.chmod(_SECRET_PATH, 0o600)  # best-effort; no-op on some platforms
        except Exception:
            pass
    except Exception:
        pass
    _secret_cache = sec
    return sec


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload_b64: str) -> str:
    return hmac.new(_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def issue(uid: str, *, ttl_s: int = DEFAULT_TTL_S, now: Optional[float] = None) -> str:
    """Mint a signed session token for ``uid`` valid for ``ttl_s`` seconds."""
    now = time.time() if now is None else now
    payload = {"uid": uid, "exp": int(now + ttl_s)}
    payload_b64 = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return payload_b64 + "." + _sign(payload_b64)


def verify(token: str, *, now: Optional[float] = None) -> Optional[dict]:
    """Return the payload iff signature is valid and unexpired, else None."""
    if not token or "." not in token:
        return None
    payload_b64, _, sig = token.partition(".")
    if not hmac.compare_digest(sig, _sign(payload_b64)):
        return None
    try:
        payload = json.loads(_unb64(payload_b64))
    except Exception:
        return None
    exp = payload.get("exp")
    now = time.time() if now is None else now
    if not isinstance(exp, (int, float)) or now >= exp:
        return None
    return payload
