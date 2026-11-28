"""The autonomy contract — a real ceiling cap + the sandbox gate on full autonomy.

Two deterministic, dependency-light rules (Primitive 2 pre-call gate) that wrap every
engine spawn:

* ``clamp_autonomy`` — the effective level is NEVER more privileged than the ceiling. This
  makes ``autonomy_ceiling`` an enforced cap, not merely a default (previously a CLI
  ``--autonomy full`` overrode an employee's ``build`` ceiling with no clamp).
* ``autonomy_blocked_reason`` — ``full`` autonomy runs the engine with NO permission gates,
  so it is grantable ONLY inside an external sandbox (a container). Off the bare host this
  refuses, fail-closed, until the WSL2/container lane exists (predicate: ``in_container``).

Pure and offline (``sandboxed`` is injectable for tests); no domain strings (Primitive 1).
"""

from __future__ import annotations

from typing import Optional

from omli.engines.environment import in_container
from omli.engines.spec import AUTONOMY_LEVELS

# The level that runs with no permission gates — permitted only inside an external sandbox.
SANDBOXED_ONLY = "full"


def _rank(level: str) -> int:
    if level not in AUTONOMY_LEVELS:
        raise ValueError(f"unknown autonomy level {level!r}; known: {AUTONOMY_LEVELS}")
    return AUTONOMY_LEVELS.index(level)


def clamp_autonomy(requested: str, ceiling: str) -> str:
    """The effective autonomy level: ``requested``, but never above ``ceiling``. Pure."""
    return requested if _rank(requested) <= _rank(ceiling) else ceiling


def autonomy_blocked_reason(level: str, *, sandboxed: Optional[bool] = None) -> Optional[str]:
    """Why ``level`` may not run, or ``None`` if permitted — the deterministic sandbox gate.

    ``sandboxed`` defaults to :func:`omli.engines.environment.in_container`; pass it
    explicitly in tests. Only ``full`` is gated; ``review`` / ``build`` always pass.
    """
    _rank(level)  # validate
    sandboxed = in_container() if sandboxed is None else sandboxed
    if level == SANDBOXED_ONLY and not sandboxed:
        return (
            "full autonomy requires an external sandbox (container); none detected — run "
            "inside the WSL2/container lane (or set OMLI_CONTAINER), or use a lower "
            "--autonomy level (build/review)"
        )
    return None
