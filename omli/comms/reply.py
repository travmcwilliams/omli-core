"""Turn a human's reply into a DecisionRecord — or into nothing at all.

The whole module is one rule: **an exact index or an exact label, or the question stands.**

That rule looks needlessly strict until you see what the alternatives did when measured
against the live system on 2026-07-27:

* Accepting "one index token anywhere in the reply" — the obvious convenience, so that
  "option 3" works — mapped ``not 3`` to 3, ``anything but 1`` to 1, ``takes 2 minutes`` to
  2 and ``wait 3 days`` to 3. Each writes an append-only ``DecisionRecord`` stamped with the
  replying human, recording a choice they never made. It cannot be unwritten: a correction
  is a second record while the false one stands in the chain forever.
* The first real reply this feature ever received was ``"Copy"``. An acknowledgement is not
  an answer. So are "ok", "got it", "thanks", "roger" — the most natural things a person
  types after reading a question.

Negation detection is deliberately NOT the remedy. "Handle ``not 3``" is an arms race
against natural language, and the fallback simply reappears in another shape. Refusing
everything inexact costs one extra round trip; accepting something inexact costs the
integrity of the chain.

Primitive 2: no model is involved in reading a reply, ever. Primitive 3: "has this been
answered?" is a query over the artifact store (:func:`outstanding_answer`), never a flag.
Primitive 4: a changed mind is a linked successor, never an edit.
"""

from __future__ import annotations

import re
from datetime import datetime
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from omli.artifacts import Artifact, ArtifactStore, succeed
from omli.comms.policy import WaitPolicy, load_wait_policy

AGENT = "comms.reply"
PACK_NAME = "comms_roundtrip"
PACK_VERSION = "0.1.0"

OWNER_MISMATCH = "reply is not from the owner"
ALREADY_ANSWERED = "this question already has a decision"
NO_OWNER = "no owner configured — failing closed"
WINDOW_EXPIRED = "reply arrived after the window closed"
WINDOW_UNPROVEN = "cannot prove the reply arrived inside the window"

#: Refusals that say nothing about the MESSAGE — the hub was not in a state to judge it.
#: A caller keeping a read cursor (:mod:`omli.comms.cursor`) must NOT mark these handled:
#: the reply is still a live answer once the configuration is fixed, and skipping it would
#: lose it permanently. Mirrors :mod:`omli.milestones.announce`, where a ``blocked`` note is
#: retried on the next wake rather than counting as announced. Every other refusal here is a
#: judgement about the message itself and does not come back.
UNJUDGED_REASONS = frozenset({NO_OWNER})

#: How long a reply is accepted for, by what the session is blocked on. Signed off 2026-07-27.
#: The durations are PACK data (``packs/comms_roundtrip.yaml`` via :mod:`omli.comms.policy`) —
#: they were a dict literal here until 2026-07-29, which made changing how long the hub waits
#: a code change, in a module whose whole job is enforcement. Unknown reasons fall to the
#: floor, never to the ceiling; that rule is structure and stays in core.

#: THE WINDOW IS THE AUTHENTICATION FACTOR (design record R1: "if the reply is within the
#: window for that task then it can assume its me"). It is not a timeout convenience — it is
#: the only thing standing between a Slack identity and a recorded human decision.
#:
#: It was NOT enforced here until 2026-07-27. A reply arriving +3063s after a 900s question
#: would have been recorded without complaint, because the poller merely stopped LOOKING
#: after the window, which is not the same as refusing. Any caller draining late silently
#: bypassed the entire authorization model.
#:
#: So a caller must now say how it knows: either it proves the reply landed inside the
#: window, or it declares a surface that authenticates independently (the cockpit, which has
#: its own identity check). There is deliberately no default — a default here would mean
#: "trusted", and that is exactly the assumption that went unexamined.

# Slack decoration a person types around a bare choice, stripped before matching so "*2*",
# "`3`", "2)" and "> 1" are still exact answers.
#
# `-` is deliberately NOT stripped from the FRONT. It was, and "-1" then became option 1 —
# a leading minus silently turned into a valid choice, the same class of defect as reading
# "not 3" as 3. A bullet like "- 1" now refuses instead, which is the correct side to err on.
_DECOR = re.compile(r"^[\s*_`>~•\.\)\]]+|[\s*_`>~\-\.\)\]]+$")
_INDEX = re.compile(r"^([0-9]{1,3})$")


@dataclass(frozen=True)
class ReplyMapping:
    """What a reply meant. `index` is 1-based, or None when the question still stands."""

    index: Optional[int]
    reason: str = ""
    matched: str = ""          # "index" | "label" | ""


@dataclass(frozen=True)
class AnswerResult:
    recorded: bool
    decision_id: Optional[str] = None
    index: Optional[int] = None
    reason: str = ""


def map_reply(text: str, options: Sequence[str]) -> ReplyMapping:
    """Map a reply to exactly one option, or refuse. Deterministic; no model, ever."""
    cleaned = _DECOR.sub("", (text or "").strip())
    if not cleaned:
        return ReplyMapping(None, "empty reply — expected an exact option number")

    m = _INDEX.fullmatch(cleaned)
    if m:
        i = int(m.group(1))
        if 1 <= i <= len(options):
            return ReplyMapping(i, matched="index")
        return ReplyMapping(None, f"{i} is not one of the {len(options)} options")

    lowered = cleaned.casefold()
    for i, option in enumerate(options, 1):
        if lowered == option.strip().casefold():
            return ReplyMapping(i, matched="label")

    # Everything else. The reply may CONTAIN a number ("not 3", "takes 2 minutes") or be a
    # perfectly polite non-answer ("Copy"); both land here, and both leave the question
    # standing. Naming the requirement in the reason lets the re-ask be specific.
    return ReplyMapping(
        None, "not an exact option number or label — reply with just the number")


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #
def outstanding_answer(spec: Artifact, store: ArtifactStore) -> Optional[Artifact]:
    """The DecisionRecord answering `spec`, if one exists (Primitive 3).

    Derived by walking the store for a successor that links back — no status field, no
    processed flag, nothing that could disagree with the chain.
    """
    for artifact in store.all():
        if artifact.kind != "DecisionRecord":
            continue
        if spec.id in artifact.provenance.predecessor_ids:
            return artifact
    return None


def answered_elsewhere(spec: Artifact, store: ArtifactStore) -> Callable[[], bool]:
    """A predicate for :func:`omli.comms.wait.wait_for_reply`'s ``interrupted``: has this
    question been answered on some OTHER surface while we were waiting?

    The other half of "closed in one surface is closed in the other". The cockpit side needs
    nothing — its pending list is derived, so an answer recorded anywhere has already left it
    (:func:`omli.viz.decisions.is_pending`). The Slack side is the half that has to *notice*,
    because a poller is mid-window and would otherwise keep asking for an answer that exists,
    then re-ask into a thread the human has already finished with.

    **It re-reads the log on every call, deliberately.** The cockpit answers in a different
    PROCESS (the viz server), so an in-memory store handed to the poller at startup can never
    see that write — it would return False forever and the check would be theatre. A store
    with no log to re-read falls back to what it holds, which is the honest best available.

    Reading rather than being told is also what keeps this Primitive 3: the question "is this
    answered?" has exactly one answer, the chain's, and no notification channel exists between
    the surfaces that could disagree with it.
    """
    log_path = getattr(store, "log_path", None)

    def check() -> bool:
        current = store
        if log_path is not None:
            try:
                current = ArtifactStore.from_log(log_path)
            except Exception:              # noqa: BLE001 - a bad read is not an answer
                current = store
        return outstanding_answer(spec, current) is not None

    return check


def answered_not_via(store: ArtifactStore, via, *,
                     pack_name: str = PACK_NAME) -> list[tuple[Artifact, Artifact]]:
    """``(spec, decision)`` for round-trip questions answered on a surface other than `via`.

    The reconcile query behind "a question answered in one surface is closed in the other".
    :func:`answered_elsewhere` serves a poller mid-window; this serves the sweep that runs
    afterwards, because by then the answered Spec has dropped out of every pending list and
    the surface that still DISPLAYS the question would otherwise never hear about it.

    `via` is a parameter, not a constant here: the surface names (``"slack"``, ``"cockpit"``)
    are the callers' vocabulary, and Primitive 1 keeps them out of core. A caller asks "which
    answers did MY surface not record?" and gets its own answer.

    It accepts a NAME OR A COLLECTION of them, because a surface can outlive its own label.
    The live store holds decisions stamped ``"channel"`` and others stamped with nothing at
    all, from before the two names above settled — a caller that recognizes only its current
    label would read its own past work as somebody else's and report it back to itself.

    Only the LATEST decision per Spec is returned. A changed mind is a second DecisionRecord
    against the same Spec, and the closing note should report the answer that stands, not
    every answer that ever stood.
    """
    mine = {str(via)} if isinstance(via, str) else {str(v) for v in via}
    latest: dict[str, tuple[Artifact, Artifact]] = {}
    specs = {s.id: s for s in store.by_kind("Spec")
             if s.provenance.pack_name == pack_name}
    for artifact in store.all():
        if artifact.kind != "DecisionRecord":
            continue
        for spec_id in artifact.provenance.predecessor_ids:
            spec = specs.get(spec_id)
            if spec is None:
                continue
            # `store.all()` is append-ordered, so a later row overwrites an earlier one and
            # what survives is the decision that stands.
            latest[spec_id] = (spec, artifact)
    return [(spec, decision) for spec, decision in latest.values()
            if str((decision.payload or {}).get("answered_via") or "") not in mine]


def window_for(spec: Artifact, *, policy: Optional[WaitPolicy] = None) -> int:
    """Seconds a reply to this question is accepted for. Unknown reason -> the floor.

    The reason on the Spec has already passed the corroboration post-gate in
    :mod:`omli.comms.roundtrip`, so a claim its options never supported was downgraded before
    it was ever persisted — nothing here can be talked into a longer window.
    """
    policy = policy or load_wait_policy()
    return policy.seconds_for(str(spec.payload.get("wait_reason", "")))


def within_window(spec: Artifact, reply_ts: str, *,
                  policy: Optional[WaitPolicy] = None) -> tuple[bool, str]:
    """Did this reply land inside the question's window? Fails closed on anything unclear."""
    if not reply_ts:
        return False, WINDOW_UNPROVEN
    try:
        replied = float(reply_ts)
        asked = datetime.fromisoformat(spec.created_at).timestamp()
    except (TypeError, ValueError):
        return False, WINDOW_UNPROVEN
    age = replied - asked
    limit = window_for(spec, policy=policy)
    if age > limit:
        return False, f"{WINDOW_EXPIRED} (+{age:.0f}s against a {limit}s window)"
    return True, ""


def answer_question(spec: Artifact, text: str, *, store: ArtifactStore,
                    answered_by: str, owner: str, answered_via: str = "",
                    reply_ts: str = "", surface_authenticated: bool = False,
                    supersede: bool = False,
                    policy: Optional[WaitPolicy] = None) -> AnswerResult:
    """Record a human's answer to `spec`, or explain why nothing was recorded.

    `surface_authenticated=True` says the CALLER authenticated the human by some means of
    its own (the cockpit's identity check). Otherwise `reply_ts` must prove the reply landed
    inside the question's window — see WINDOWS_S. One or the other is required; there is no
    unauthenticated path.
    """
    # WHO. An empty allowlist means "not configured", never "anyone" (fail closed).
    if not owner:
        return AnswerResult(False, reason=NO_OWNER)
    if answered_by != owner:
        return AnswerResult(False, reason=OWNER_MISMATCH)

    # HOW WE KNOW. For a Slack reply the window IS the factor, so it must be proven; a
    # surface with its own authentication vouches instead. Never neither.
    if not surface_authenticated:
        ok, why = within_window(spec, reply_ts, policy=policy)
        if not ok:
            return AnswerResult(False, reason=why)

    # ALREADY ANSWERED. Read from the chain, so re-draining the same reply is safe and no
    # bookkeeping can drift out of step with the artifacts.
    existing = outstanding_answer(spec, store)
    if existing is not None and not supersede:
        return AnswerResult(False, decision_id=existing.id, reason=ALREADY_ANSWERED)

    options = tuple(spec.payload.get("options") or ())
    mapping = map_reply(text, options)
    if mapping.index is None:
        return AnswerResult(False, reason=mapping.reason)

    # A changed mind is a SECOND DecisionRecord succeeding the same Spec, naming the answer
    # it supersedes in its payload. It cannot succeed the prior DecisionRecord: `succeed()`
    # requires each kind to advance strictly along the chain, so DecisionRecord ->
    # DecisionRecord is rejected outright. That constraint is right — it stops the chain
    # growing a same-kind tail that no longer describes progress — and the supersede link
    # belongs in the payload, where it is data rather than a fake step forward.
    predecessor = spec
    payload = {
        "kind": "session_answer",
        "chosen_index": mapping.index,
        "chosen_option": options[mapping.index - 1],
        "matched_on": mapping.matched,
        "raw_reply": text,
        "answered_by": answered_by,
        "answered_via": answered_via,
        "reply_ts": reply_ts,
        # R5: the action stays attached to the work item that asked.
        "work_item": spec.payload.get("work_item", ""),
        "project": spec.payload.get("project", ""),
        "supersedes": existing.id if (supersede and existing is not None) else "",
    }
    decision = succeed(predecessor, "DecisionRecord", payload,
                       agent=AGENT, pack_name=PACK_NAME, pack_version=PACK_VERSION)
    store.write(decision)
    return AnswerResult(True, decision_id=decision.id, index=mapping.index)
