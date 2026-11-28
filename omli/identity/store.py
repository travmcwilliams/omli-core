"""UserStore — append-only identity events folded to current users.

Mirrors ``omli.sprints.store.SprintStore``: each change to a user is one JSONL line
in ``var/users.jsonl``; the current state is a left-fold of those events (last event
per field wins), keyed by ``uid``. Nothing is ever rewritten — "deleting" a user is an
appended ``disabled`` event, not a removed line. This keeps identity on the same
append-only footing as the rest of the core (primitive 4), so the question "who could
log in, and who changed their role/password and when" is answerable from the log alone.

Event kinds (one per line):
    {"type":"user_created","uid","username","role","at"}
    {"type":"password_set","uid","algo","iterations","salt","hash","at"}
    {"type":"role_changed","uid","role","by","at"}
    {"type":"disabled","uid","by","at"}
    {"type":"key_enrolled","uid","pubkey_id","pem","algo","by","at"}
    {"type":"key_revoked","uid","pubkey_id","by","at"}

Enrolled keys are the *public* half of a user's ed25519 auth key(s) — safe to keep in
the log. Revocation is an appended ``key_revoked`` event (never a rewrite), so "which
keys could log in, and when each was enrolled/revoked" is answerable from the log alone.
The private key never touches this store: it stays off-repo, human-held (see the
LocalSign ceremony tool). Verification lives in ``omli.identity.keyauth`` (the gate).
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from omli.identity.passwords import hash_password, verify_password

USERS_LOG = "var/users.jsonl"
ROLES = ("admin", "member")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_uid() -> str:
    return "u_" + secrets.token_hex(4)


@dataclass(frozen=True)
class EnrolledKey:
    """One active enrolled public key for a user — the public half only, safe to expose.

    ``pubkey_id`` is the sha256 fingerprint (see ``omli.identity.keyauth``); ``pem`` is the
    PEM-encoded public key used to verify a challenge signature.
    """

    pubkey_id: str
    pem: str
    algo: str
    enrolled_at: str
    enrolled_by: str


@dataclass(frozen=True)
class User:
    """The folded current state of one identity. Secrets included; strip before sending."""

    uid: str
    username: str
    role: str          # one of ROLES
    disabled: bool
    algo: str
    iterations: int
    salt: str
    pw_hash: str
    created_at: str
    updated_at: str
    enrolled_keys: tuple[EnrolledKey, ...] = ()   # active (non-revoked) auth public keys

    def public(self) -> dict[str, Any]:
        """User dict with password material stripped — safe to return to clients."""
        return {
            "uid": self.uid,
            "username": self.username,
            "role": self.role,
            "disabled": self.disabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "keys": [{"pubkey_id": k.pubkey_id, "algo": k.algo,
                      "enrolled_at": k.enrolled_at} for k in self.enrolled_keys],
        }


class UserStore:
    """Append-only identity events; reduces to one ``User`` per uid."""

    def __init__(self, path: str | Path = USERS_LOG) -> None:
        self._path = Path(path)
        self._users: dict[str, dict[str, Any]] = {}   # uid -> working record
        self._by_name: dict[str, str] = {}            # username -> uid
        if self._path.exists():
            self._load()

    # --- fold ---------------------------------------------------------------

    def _load(self) -> None:
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            self._apply(rec)

    def _apply(self, rec: dict[str, Any]) -> None:
        kind = rec.get("type")
        uid = rec.get("uid")
        if not uid:
            return
        at = rec.get("at", "")
        if kind == "user_created":
            username = str(rec.get("username", ""))
            self._users[uid] = {
                "uid": uid, "username": username,
                "role": rec.get("role", "member"), "disabled": False,
                "algo": "", "iterations": 0, "salt": "", "pw_hash": "",
                "keys": {},   # pubkey_id -> record (with a "revoked" flag)
                "created_at": at, "updated_at": at,
            }
            self._by_name[username] = uid
            return
        user = self._users.get(uid)
        if user is None:
            return
        if kind == "password_set":
            user["algo"] = str(rec.get("algo", ""))
            user["iterations"] = int(rec.get("iterations", 0) or 0)
            user["salt"] = str(rec.get("salt", ""))
            user["pw_hash"] = str(rec.get("hash", ""))
        elif kind == "role_changed":
            user["role"] = str(rec.get("role", user["role"]))
        elif kind == "disabled":
            user["disabled"] = True
        elif kind == "key_enrolled":
            pubkey_id = str(rec.get("pubkey_id", ""))
            if not pubkey_id:
                return
            user.setdefault("keys", {})[pubkey_id] = {
                "pubkey_id": pubkey_id, "pem": str(rec.get("pem", "")),
                "algo": str(rec.get("algo", "ed25519")),
                "enrolled_at": at, "enrolled_by": str(rec.get("by", "")),
                "revoked": False,
            }
        elif kind == "key_revoked":
            key = user.setdefault("keys", {}).get(str(rec.get("pubkey_id", "")))
            if key is not None:
                key["revoked"] = True
        else:
            return
        if at:
            user["updated_at"] = at

    def _append(self, rec: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        self._apply(rec)

    # --- mutations (each is an appended event, never a rewrite) -------------

    def create_user(self, username: str, password: str, role: str = "member") -> User:
        username = str(username).strip()
        if not username:
            raise ValueError("username required")
        if username in self._by_name:
            raise ValueError(f"username already exists: {username!r}")
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")
        uid = _new_uid()
        while uid in self._users:
            uid = _new_uid()
        self._append({"type": "user_created", "uid": uid, "username": username,
                      "role": role, "at": _utc_now_iso()})
        self._append({"type": "password_set", "uid": uid, "at": _utc_now_iso(),
                      **hash_password(password)})
        return self.by_uid(uid)  # type: ignore[return-value]

    def set_password(self, uid: str, password: str) -> User:
        if uid not in self._users:
            raise KeyError(uid)
        self._append({"type": "password_set", "uid": uid, "at": _utc_now_iso(),
                      **hash_password(password)})
        return self.by_uid(uid)  # type: ignore[return-value]

    def change_role(self, uid: str, role: str, *, by: str) -> User:
        if uid not in self._users:
            raise KeyError(uid)
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")
        self._append({"type": "role_changed", "uid": uid, "role": role,
                      "by": by, "at": _utc_now_iso()})
        return self.by_uid(uid)  # type: ignore[return-value]

    def disable(self, uid: str, *, by: str) -> User:
        """Append a `disabled` event — the append-only equivalent of deletion."""
        if uid not in self._users:
            raise KeyError(uid)
        self._append({"type": "disabled", "uid": uid, "by": by, "at": _utc_now_iso()})
        return self.by_uid(uid)  # type: ignore[return-value]

    def enroll_key(self, uid: str, pubkey_pem: str, pubkey_id: str,
                   algo: str = "ed25519", *, by: str) -> User:
        """Enroll a user's public auth key (the public half only). ``pubkey_id`` is the
        caller-computed fingerprint (``omli.identity.keyauth.public_key_id``) — kept out
        of this store so the always-loaded user store never needs the crypto backend.
        Re-enrolling a previously-revoked id reactivates it (a fresh enroll event)."""
        if uid not in self._users:
            raise KeyError(uid)
        if not pubkey_pem or not pubkey_id:
            raise ValueError("pubkey_pem and pubkey_id are required")
        self._append({"type": "key_enrolled", "uid": uid, "pubkey_id": pubkey_id,
                      "pem": pubkey_pem, "algo": algo, "by": by, "at": _utc_now_iso()})
        return self.by_uid(uid)  # type: ignore[return-value]

    def revoke_key(self, uid: str, pubkey_id: str, *, by: str) -> User:
        """Revoke an enrolled key by appending a `key_revoked` event (never a rewrite)."""
        if uid not in self._users:
            raise KeyError(uid)
        self._append({"type": "key_revoked", "uid": uid, "pubkey_id": pubkey_id,
                      "by": by, "at": _utc_now_iso()})
        return self.by_uid(uid)  # type: ignore[return-value]

    # --- reads --------------------------------------------------------------

    def by_uid(self, uid: str) -> Optional[User]:
        user = self._users.get(uid)
        return self._freeze(user) if user else None

    def by_username(self, username: str) -> Optional[User]:
        uid = self._by_name.get(username)
        return self.by_uid(uid) if uid else None

    def all(self) -> tuple[User, ...]:
        return tuple(self._freeze(u) for u in self._users.values())

    def is_empty(self) -> bool:
        return not self._users

    def events(self) -> list[dict[str, Any]]:
        """The raw append-only event log (secrets included — admin/audit use only)."""
        if not self._path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def verify(self, username: str, password: str) -> Optional[User]:
        """Return the User iff the password matches and the account is enabled."""
        user = self._users.get(self._by_name.get(username, ""))
        if user is None or user["disabled"] or not user["pw_hash"]:
            return None
        ok = verify_password(password, algo=user["algo"], iterations=user["iterations"],
                             salt=user["salt"], hash=user["pw_hash"])
        return self._freeze(user) if ok else None

    @staticmethod
    def _freeze(user: dict[str, Any]) -> User:
        keys = tuple(
            EnrolledKey(k["pubkey_id"], k["pem"], k["algo"], k["enrolled_at"],
                        k["enrolled_by"])
            for k in user.get("keys", {}).values() if not k.get("revoked")
        )
        return User(
            uid=user["uid"], username=user["username"], role=user["role"],
            disabled=user["disabled"], algo=user["algo"], iterations=user["iterations"],
            salt=user["salt"], pw_hash=user["pw_hash"],
            created_at=user["created_at"], updated_at=user["updated_at"],
            enrolled_keys=keys,
        )
