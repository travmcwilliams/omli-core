"""What ``packs/comms_roundtrip.yaml`` says: how long the hub waits, and whose answer counts.

The wait is most of the module, and it is two rules:

**The durations are pack data** (Primitive 1). ``packs/comms_roundtrip.yaml`` owns every
number and every matching term; core owns the enum, the floor rule, and the word-boundary
match. They lived as a dict literal in :mod:`omli.comms.reply` until this module existed,
which meant changing how long the hub waits was a code change.

**A longer wait must be corroborated** (Primitive 2). ``wait_reason`` travels beside a
model-written summary, and a summarizer that can nominate ``run_approval`` can hold a terminal
for ten minutes by asserting it. So any reason worth more than the floor is checked
deterministically against the options the session actually proposed: at least one option must
name the kind of work the reason claims. Uncorroborated claims fall to the floor.

The failure direction is deliberate and one-way. An unverifiable claim SHORTENS the wait,
never lengthens it — a too-short wait costs latency and the Spec still stands (it remains
answerable from the cockpit), while a too-long wait blocks a terminal, and across parallel
sessions that compounds into real dead time.

The pack also names the one **owner** whose answers the chain records
(:func:`answer_owner`) — the same value for every surface, where it used to be a constant in
one caller and absent from the other. Empty means not configured, which every reader must
treat as nobody.

Loaded once per path and cached: this is read on every reply-window check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional, Sequence

import yaml

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_PACK = _REPO / "packs" / "comms_roundtrip.yaml"


class WaitPolicyError(ValueError):
    """The pack is malformed. Raised loudly — a silently-defaulted wait is a silent leash."""


@dataclass(frozen=True)
class WaitReason:
    """One member of the closed enum: a name, a duration, and what proves it."""

    name: str
    seconds: int
    corroboration: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class Corroboration:
    """The post-gate's verdict on a claimed wait_reason."""

    reason: str          # the EFFECTIVE reason — what actually governs the wait
    seconds: int
    claimed: str         # what was asked for
    downgraded: bool
    why: str = ""


@dataclass(frozen=True)
class WaitPolicy:
    policy_id: str
    policy_version: str
    reasons: Mapping[str, WaitReason]
    floor_reason: str
    poll_interval_s: float

    @property
    def floor_seconds(self) -> int:
        return self.reasons[self.floor_reason].seconds

    def seconds_for(self, reason: str) -> int:
        """The wait a reason draws. Unknown reasons fall to the floor, never to the ceiling."""
        entry = self.reasons.get(str(reason or ""))
        return entry.seconds if entry is not None else self.floor_seconds

    def corroborate(self, claimed: str, options: Sequence[str]) -> Corroboration:
        """Decide the EFFECTIVE wait_reason for a question. Deterministic; no model.

        A reason at or below the floor needs nothing. Anything longer must be named by at
        least one proposed option — that is the only evidence a summarizer cannot fabricate,
        because the options come from the session, not from the model.
        """
        claimed = str(claimed or "")
        entry = self.reasons.get(claimed)
        if entry is None:
            return self._floor(claimed, f"unrecognized wait_reason {claimed!r}" if claimed
                               else "no wait_reason given")
        if entry.seconds <= self.floor_seconds:
            return Corroboration(entry.name, entry.seconds, claimed, downgraded=False)
        hit = _first_match(entry.corroboration, options)
        if hit is None:
            return self._floor(
                claimed,
                f"no proposed option names {claimed!r} work — the claim is uncorroborated")
        return Corroboration(entry.name, entry.seconds, claimed, downgraded=False,
                             why=f"corroborated by {hit!r}")

    def _floor(self, claimed: str, why: str) -> Corroboration:
        return Corroboration(self.floor_reason, self.floor_seconds, claimed,
                             downgraded=True, why=why)


def _first_match(terms: Sequence[str], options: Sequence[str]) -> Optional[str]:
    """The first term appearing as a WHOLE WORD in any option, or None.

    Whole-word, so "run" is not found inside "runtime" and "pr" is not found inside
    "approve" — the same substring trap that made a reply mapper read "not 3" as 3.
    """
    if not terms:
        return None
    haystack = " \n ".join(str(o) for o in options)
    for term in terms:
        if re.search(rf"(?<!\w){re.escape(str(term))}(?!\w)", haystack, re.I):
            return str(term)
    return None


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def parse_wait_policy(data: Mapping) -> WaitPolicy:
    """Validate a wait-policy mapping. Loud on anything ambiguous."""
    if not isinstance(data, Mapping):
        raise WaitPolicyError("wait policy must be a mapping")
    wait = data.get("wait")
    if not isinstance(wait, Mapping):
        raise WaitPolicyError("wait policy is missing its 'wait' section")

    raw = wait.get("reasons")
    if not isinstance(raw, Mapping) or not raw:
        raise WaitPolicyError("wait.reasons must be a non-empty mapping")

    reasons: dict[str, WaitReason] = {}
    for name, body in raw.items():
        if not isinstance(body, Mapping):
            raise WaitPolicyError(f"wait.reasons.{name} must be a mapping")
        seconds = body.get("seconds")
        if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
            raise WaitPolicyError(f"wait.reasons.{name}.seconds must be a positive integer")
        reasons[str(name)] = WaitReason(
            name=str(name), seconds=seconds,
            corroboration=tuple(str(t) for t in (body.get("corroboration") or ())),
            description=str(body.get("description") or ""),
        )

    floor_reason = str(wait.get("floor_reason") or "")
    if floor_reason not in reasons:
        raise WaitPolicyError(
            f"wait.floor_reason {floor_reason!r} is not one of {sorted(reasons)}")
    floor_seconds = reasons[floor_reason].seconds

    # A reason worth more than the floor with nothing to prove it would be free for the
    # asking — which is exactly the leash-lengthening this policy exists to prevent. Refuse
    # to load it rather than quietly granting it.
    for entry in reasons.values():
        if entry.seconds > floor_seconds and not entry.corroboration:
            raise WaitPolicyError(
                f"wait.reasons.{entry.name} grants {entry.seconds}s (over the {floor_seconds}s "
                f"floor) but declares no corroboration — an unearnable claim would be free")
        if entry.seconds < floor_seconds:
            raise WaitPolicyError(
                f"wait.reasons.{entry.name} grants {entry.seconds}s, under the "
                f"{floor_seconds}s floor — the floor must be the shortest wait")

    interval = wait.get("poll_interval_seconds", 5)
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval <= 0:
        raise WaitPolicyError("wait.poll_interval_seconds must be a positive number")

    return WaitPolicy(
        policy_id=str(data.get("policy_id") or ""),
        policy_version=str(data.get("policy_version") or ""),
        reasons=reasons,
        floor_reason=floor_reason,
        poll_interval_s=float(interval),
    )


def load_wait_policy(path: Optional[Path] = None) -> WaitPolicy:
    """Load and validate the wait policy. Cached per resolved path."""
    return _load_cached(Path(path or DEFAULT_PACK).resolve())


@lru_cache(maxsize=8)
def _load_cached(path: Path) -> WaitPolicy:
    return parse_wait_policy(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


# --------------------------------------------------------------------------- #
# Who may answer — the other thing this pack says
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=8)
def answer_owner(path: Optional[Path] = None) -> str:
    """The one id whose answers the chain records, from ``answer.owner`` in the pack.

    Empty means NOT CONFIGURED, and every caller must treat that as nobody rather than as
    anyone — :func:`omli.comms.reply.answer_question` already does, refusing with
    ``NO_OWNER``. Returning "" here rather than raising is what lets that single fail-closed
    rule live in one place instead of being re-implemented at each surface.

    A missing or malformed pack yields "" for the same reason: the failure direction for "who
    is authorized" must never be openness.
    """
    p = Path(path or DEFAULT_PACK).resolve()
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return ""
    answer = data.get("answer") if isinstance(data, Mapping) else None
    if not isinstance(answer, Mapping):
        return ""
    return str(answer.get("owner") or "").strip()
