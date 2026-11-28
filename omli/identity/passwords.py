"""Password hashing — stdlib PBKDF2-HMAC-SHA256, constant-time verify.

PBKDF2 (not scrypt/bcrypt/argon2): it is the only strong KDF guaranteed present in
the standard library on every platform, and it is deterministic given (salt,
iterations), so a stored hash re-verifies anywhere. A hash is a self-describing
dict — ``{algo, iterations, salt, hash}`` — so the iteration count can rise over
time without breaking old hashes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Mapping

ALGO = "pbkdf2_sha256"
ITERATIONS = 600_000
SALT_BYTES = 16


def hash_password(password: str, *, iterations: int = ITERATIONS) -> dict[str, Any]:
    """Return a self-describing hash record for ``password``."""
    if not password:
        raise ValueError("password must be non-empty")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {"algo": ALGO, "iterations": iterations, "salt": salt.hex(), "hash": digest.hex()}


def verify_password(password: str, *, algo: str, iterations: int, salt: str, hash: str) -> bool:
    """Constant-time check of ``password`` against a stored hash record."""
    if algo != ALGO:
        return False
    try:
        salt_b = bytes.fromhex(salt)
        expected = bytes.fromhex(hash)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_b, int(iterations))
    return hmac.compare_digest(digest, expected)


def verify_record(password: str, record: Mapping[str, Any]) -> bool:
    """Convenience: verify against a ``{algo, iterations, salt, hash}`` mapping."""
    return verify_password(
        password,
        algo=str(record.get("algo", "")),
        iterations=int(record.get("iterations", 0) or 0),
        salt=str(record.get("salt", "")),
        hash=str(record.get("hash", "")),
    )
