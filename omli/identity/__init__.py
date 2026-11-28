"""Human identity for OMLi — users, sessions, auth, presence.

This package adds the human-actor dimension the core never had: who logged in,
who edited what, who is present right now. It follows the same primitives as the
rest of the core — identity is an append-only event log folded to current state
(mirroring ``omli.sprints.store``), sessions are stateless, and presence is the
one deliberately-ephemeral surface (it is not workflow state, so it is never
persisted). No domain logic lives here.
"""

from __future__ import annotations

from omli.identity.keyauth import (
    issue_challenge,
    public_key_id,
    verify_login,
    verify_token,
)
from omli.identity.store import ROLES, EnrolledKey, User, UserStore

__all__ = [
    "User", "UserStore", "ROLES", "EnrolledKey",
    "public_key_id", "issue_challenge", "verify_token", "verify_login",
]
