"""Key-based human authentication — ed25519 challenge-response (a deterministic gate).

The password path (``store.verify``) proves *what you know*; this proves *what you hold*:
the verifier issues a random challenge, the human signs it with a private key that never
leaves their machine (via the LocalSign ceremony tool), and this module verifies the
signature against a **public** key the admin enrolled on the user log. It is Primitive 2
in its purest form — a rule-based check, no model in the loop, that fails closed on every
malformed or absent input and only ever returns a verified ``User`` or ``None``.

Token contract (interop with ``tools/ceremony/core.sign_challenge``): the signed bytes are
``b"localsign-auth-v1\\n" + challenge`` (domain-separated so an auth signature can't be a
file/message signature), and the token is base64url(JSON) carrying the challenge, the
signature, and the signer's ``pubkey_id``. ``tests/test_identity_keyauth.py`` pins this
interop so the client and the server can never silently drift apart.

The private key is never handled here — only the enrolled public key. ``cryptography`` is
the optional signing dep (``omli[sign]``); absent it, verification fails closed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Optional

from omli.identity.store import User, UserStore

# MUST equal tools/ceremony/core._CTX["auth"] — the interop contract (pinned by a test).
_AUTH_CTX = b"localsign-auth-v1"


def _backend():
    """Lazy optional import of the ed25519 verify primitives; None when unavailable."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        return serialization, Ed25519PublicKey
    except ImportError:
        return None


def public_key_id(pubkey_pem: str | bytes) -> str:
    """The stable 16-hex fingerprint of a public key (sha256 over its raw bytes).

    Same construction as ``tools/ceremony/core.fingerprint`` and
    ``omli.integrity.signer._fingerprint`` so a key has one id everywhere. Raises if the
    crypto backend is missing or the PEM is unparseable (enrollment must fail loud)."""
    backend = _backend()
    if backend is None:
        raise RuntimeError("computing a pubkey id needs the 'cryptography' package "
                           "(pip install 'omli[sign]')")
    serialization, _ = backend
    pem = pubkey_pem.encode("utf-8") if isinstance(pubkey_pem, str) else pubkey_pem
    pub = serialization.load_pem_public_key(pem)
    raw = pub.public_bytes(encoding=serialization.Encoding.Raw,
                           format=serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def issue_challenge() -> str:
    """A fresh random challenge for one login attempt. The caller (a session-bearing
    server) is responsible for binding it to the attempt and expiring it after use —
    this module only proves a given token signs a given challenge."""
    return "omli-auth-" + secrets.token_urlsafe(24)


def _auth_message(challenge: str) -> bytes:
    return _AUTH_CTX + b"\n" + challenge.encode("utf-8")


def verify_token(pubkey_pem: str | bytes, expected_challenge: str, token: str) -> bool:
    """True iff ``token`` is a valid signature over ``expected_challenge`` by the private
    key matching ``pubkey_pem``. Fails closed on anything malformed, a challenge mismatch
    (replay of a token minted for a different challenge), or a missing crypto backend."""
    backend = _backend()
    if backend is None:
        return False
    serialization, _ = backend
    try:
        from cryptography.exceptions import InvalidSignature

        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        data = json.loads(raw)
        if data.get("challenge") != expected_challenge:
            return False        # token is for a different challenge — no replay
        signature = base64.b64decode(data["sig"])
        pem = pubkey_pem.encode("utf-8") if isinstance(pubkey_pem, str) else pubkey_pem
        public_key = serialization.load_pem_public_key(pem)
        public_key.verify(signature, _auth_message(expected_challenge))
        return True
    except InvalidSignature:
        return False
    except Exception:           # unparseable token / key / sig — fail closed
        return False


def verify_login(store: UserStore, username: str, challenge: str,
                 token: str) -> Optional[User]:
    """The gate: return the ``User`` iff the token is a valid signature over ``challenge``
    by ANY of the user's active enrolled keys, and the account is enabled. Otherwise None.

    Deterministic and side-effect-free — issuing a session on success is the caller's job
    (mirrors how ``store.verify`` returns a User without minting a cookie)."""
    user = store.by_username(username)
    if user is None or user.disabled or not user.enrolled_keys:
        return None
    for key in user.enrolled_keys:
        if verify_token(key.pem, challenge, token):
            return user
    return None
