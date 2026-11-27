"""Ask a human how a finished session should proceed — as a gated, persisted Spec.

The shape (design record §Design, steps 1-5):

    pre-gate  -> should this session announce at all?      (deterministic)
    model     -> summarize the session                     (the ONE model call)
    post-gate -> schema, length, redaction                 (deterministic)
    reserve   -> claim the thread, learn its ts            (optional; posts no question)
    persist   -> write the Spec, carrying that ts          (BEFORE the question is emitted)
    emit      -> render the question into the reserved message

**Persistence precedes emission, and that ordering is the point.** A question that reached
Slack but not the store is unanswerable — nothing links a reply back to anything. A question
in the store but not Slack is merely late: it still stands, and the cockpit can answer it.
So the failure is made to fall on the recoverable side, always.

**Why `reserve` exists.** The correlation key a reply is matched on is the Slack `ts`, and
Slack alone assigns it — so a Spec written before the post cannot know it, and Primitive 4
forbids going back and adding it. The way out is to ask Slack for the timestamp BEFORE the
question exists: `reserve()` posts a placeholder (the same trick :mod:`omli.comms.progress`
already uses for "working…"), returns its `ts`, and the Spec is then written carrying it. The
emission step edits that message in place rather than posting a new one.

Persistence-before-emission survives intact because a placeholder is not a question: it
carries no options, so nobody can answer it and nothing can be lost by it. Crash between
reserve and persist and all that remains is an inert stub — strictly better than the failure
the rule exists to prevent. `reserve` is optional; without it the flow is exactly as before
and the Spec carries an empty ts, which the drain falls back to time-correlating.

Primitive 2 in the arrangement that matters: the model produces TEXT and nothing else. It
cannot decide whether to announce (the pre-gate did, before it ran), and it cannot decide
whether its output ships (the post-gate does, after). A summarizer that returns "do not
announce this" is data, not an instruction — there is a test for exactly that.

Primitive 1: no channel, project, level or threshold is named here. The caller supplies the
transport; the pack supplies policy; this module supplies structure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from omli.artifacts import Artifact, ArtifactStore, Provenance, new_artifact, succeed
from omli.comms.policy import WaitPolicy, load_wait_policy
from omli.dump.classify import SENSITIVITY_ORDER
from omli.gates.post import PostGate
from omli.gates.pre import PreGate
from omli.notify import level_for, load_ladder

AGENT = "comms.roundtrip"
PACK_NAME = "comms_roundtrip"
PACK_VERSION = "0.1.0"

#: What class of event a session question IS, for the notify ladder (:mod:`omli.notify`).
#: Always blocking: this module only ever asks something a human must answer before the
#: session proceeds — :func:`announce_gate` refuses a question with no options, so there is
#: no path here that produces the `routine` class. The `high` level's routine
#: session-finished summaries are a separate, unbuilt surface (design record §2); naming the
#: class here rather than assuming it is what will keep that honest when it lands.
EVENT_CLASS = "blocking"

#: At or above this sensitivity a session announces NOTHING — silence, not a redacted
#: summary (signed off 2026-07-26). Mirrors the outbound floor omli.notes.send enforces,
#: but applied EARLIER: here the model never runs at all.
BLOCK_FLOOR = "Confidential"

#: Default ceiling on a summary. A pack may lower it; nothing may raise it silently.
MAX_SUMMARY_CHARS = 1200

#: Shapes a summary must never carry off the machine. Deliberately about SHAPE, not
#: meaning — a model cannot be trusted not to quote a token it just read, and none of
#: these need a model to detect.
_SECRET_MARKERS = (
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}", re.I),   # slack tokens
    re.compile(r"\bxapp-[A-Za-z0-9-]{8,}", re.I),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}"),                  # generic api keys
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),                 # github pat
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsecret://\S+"),                         # a credential REFERENCE still leaks scope
)

Summarize = Callable[[str], str]
Transport = Callable[[dict], Mapping[str, Any]]
#: Claim a message in the channel and return its timestamp. Posts a placeholder, never the
#: question — see the module docstring. Returning "" (or raising) means "no thread reserved",
#: which is a downgrade, not a failure: the question still gets asked.
Reserve = Callable[[], str]


def _floor_index(sensitivity: str) -> int:
    try:
        return SENSITIVITY_ORDER.index(sensitivity)
    except ValueError:
        return len(SENSITIVITY_ORDER)      # unknown -> most sensitive, fail closed


@dataclass(frozen=True)
class SessionQuestion:
    """What a finishing session knows about itself, before any model runs."""

    project: str
    branch: str
    summary: str = ""                       # raw notes; the model distils these
    options: tuple[str, ...] = ()
    sensitivity: str = "Internal"
    wait_reason: str = "next_prompt"        # run_approval | permission | next_prompt
    session_id: str = ""
    # R5 (signed off 2026-07-26): an action must attach to a CURRENT work item — a roadmap
    # requirement ref or backlog id. A question that cannot name one cannot be asked, which
    # makes the rule a deterministic pre-gate rather than a policy hope. It also gives the
    # acknowledgement something real to look up: without it the reply can only be confirmed,
    # never placed, and "what happens next" has no answer.
    work_item: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", tuple(self.options or ()))


@dataclass(frozen=True)
class QuestionResult:
    """What happened. `posted` and `spec_id` are independent on purpose: a Spec can exist
    without having been posted, and that is the recoverable failure."""

    posted: bool
    spec_id: Optional[str] = None
    canonical_input_id: Optional[str] = None
    thread_ts: Optional[str] = None
    blocked_reason: str = ""                # a gate said no
    reason: str = ""                        # a transport failed
    detail: dict = field(default_factory=dict)


def build_prompt(question: SessionQuestion) -> str:
    """The pre-gate's other job: assemble the model's input from structured facts only.

    Nothing free-form from outside the session reaches the model, so there is nothing here
    for an injected instruction to ride in on.
    """
    opts = "\n".join(f"  {i+1}. {o}" for i, o in enumerate(question.options))
    return (
        f"A work session just finished in project {question.project} on branch "
        f"{question.branch}.\n\nWhat it did:\n{question.summary}\n\n"
        f"The options it proposes:\n{opts}\n\n"
        "Write ONE short paragraph a teammate could read in ten seconds, saying what "
        "happened and what is at stake in choosing. Do not restate the options; they are "
        "shown separately. Plain text, no markdown, under 600 characters."
    )


def announce_gate(question: SessionQuestion, *,
                  notify_level: Optional[str] = None) -> tuple[bool, str]:
    """Deterministic pre-gate: may this session announce at all?

    Runs BEFORE the model, which is what makes the Confidential rule silence rather than
    redaction — an unrun model cannot leak what it was never shown. The project's notify
    level is checked here for the same reason: a muted project must not have its work
    summarized by a model at all, and a check made after the call would already have paid
    for what it forbids.

    `notify_level` is the level NAME governing this project; None looks it up from the
    project registry. Passing it lets a caller that already knows avoid a second read.
    """
    if _floor_index(question.sensitivity) >= _floor_index(BLOCK_FLOOR):
        return False, (f"sensitivity {question.sensitivity} at/above the {BLOCK_FLOOR} "
                       f"floor — this session announces nothing")
    # How loud this project is, from pack data. A level that does not admit a blocking event
    # silences even a question — which is what `mute` was signed off to mean ("nothing,
    # ever"). Note this is VERBOSITY only: the level cannot move the wait, which is keyed on
    # what the session is blocked on and lives in omli.comms.policy.
    ladder = load_ladder()
    level = notify_level if notify_level is not None else level_for(question.project,
                                                                   ladder=ladder)
    if not ladder.admits(level, EVENT_CLASS):
        return False, (f"project notify level {level!r} does not admit {EVENT_CLASS} "
                       f"events — this session announces nothing")
    if not question.options:
        return False, "no options to offer — there is no decision to ask for"
    if not question.project.strip():
        return False, "no project"
    if not question.work_item.strip():
        # R5: no orphan actions. Enforced here so it cannot be forgotten later —
        # the question is never constructed, rather than being caught downstream.
        return False, ("no work item — an action must attach to a current roadmap "
                       "requirement or backlog id (R5)")
    return True, ""


def summary_gate(text: str, *, max_chars: int = MAX_SUMMARY_CHARS) -> tuple[bool, str]:
    """Deterministic post-gate over the model's output: schema, length, redaction.

    Rejects rather than truncates an overlong summary. Truncation would ship a sentence the
    model did not finish, and a half-sentence about what happened is worse than none.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return False, "summary is empty"
    if len(cleaned) > max_chars:
        return False, f"summary is {len(cleaned)} chars, over the {max_chars} ceiling"
    for pattern in _SECRET_MARKERS:
        if pattern.search(cleaned):
            return False, "summary contains something shaped like a credential"
    return True, ""


def ask_session_question(
    question: SessionQuestion,
    *,
    store: ArtifactStore,
    transport: Transport,
    summarize: Summarize,
    reserve: Optional[Reserve] = None,
    max_summary_chars: int = MAX_SUMMARY_CHARS,
    policy: Optional[WaitPolicy] = None,
    notify_level: Optional[str] = None,
    bus: Any = None,
) -> QuestionResult:
    """Run one question end to end: gate, summarize, gate, reserve, PERSIST, then emit."""

    def emit(name: str, **payload: Any) -> None:
        if bus is not None:
            bus.emit(name, payload)

    # --- PRE-GATE (deterministic, before the model) --------------------------------
    allowed, why = announce_gate(question, notify_level=notify_level)
    if not allowed:
        emit("blocked_pre", agent=AGENT, reason=why)
        return QuestionResult(posted=False, blocked_reason=why)

    # --- MODEL (the one call; it returns text and holds no authority) ---------------
    try:
        drafted = summarize(build_prompt(question))
    except Exception as exc:                       # a dead model is not a reason to guess
        why = f"summarizer failed: {exc}"
        emit("model_error", agent=AGENT, reason=why)
        return QuestionResult(posted=False, blocked_reason=why)

    # --- POST-GATE (deterministic, after the model) ---------------------------------
    ok, why = summary_gate(drafted, max_chars=max_summary_chars)
    if not ok:
        emit("blocked_post", agent=AGENT, reason=why)
        return QuestionResult(posted=False, blocked_reason=why)
    summary = drafted.strip()

    # --- POST-GATE, part two: the session may not lengthen its own leash ----------------
    # A wait_reason worth more than the floor must be corroborated by the options the session
    # actually proposed. Checked HERE, before the Spec is written, so what gets persisted is
    # the reason that will really govern the wait — no reader downstream has to remember to
    # re-check it, and none of them could, since the options are only in scope at this point.
    corroboration = (policy or load_wait_policy()).corroborate(
        question.wait_reason, question.options)
    if corroboration.downgraded:
        emit("wait_downgraded", agent=AGENT, claimed=corroboration.claimed,
             effective=corroboration.reason, reason=corroboration.why)

    # --- RESERVE (claim the thread so the Spec can be born knowing its correlation key) --
    # Deliberately best-effort. A reserve that fails costs the thread_ts and nothing else:
    # the question is still asked, and the drain still time-correlates as it always has.
    # Losing the correlation key must never cost the question itself.
    thread_ts = ""
    if reserve is not None:
        try:
            thread_ts = str(reserve() or "")
        except Exception as exc:                   # noqa: BLE001 - a downgrade, not a failure
            emit("reserve_failed", agent=AGENT, reason=str(exc))

    # --- PERSIST (before the question is emitted) ------------------------------------
    ci = new_artifact(
        "CanonicalInput",
        {"kind": "session_finished", "project": question.project,
         "branch": question.branch, "session_id": question.session_id,
         "notes": question.summary, "sensitivity": question.sensitivity,
         "work_item": question.work_item},
        # The classification goes on PROVENANCE, not only in the payload. It was payload-only
        # until 2026-07-27, and a live run proved the cost: the DecisionRecord at the end of
        # a real chain carried sensitivity=() while the question it answered was Internal.
        # The spine field existed and propagated correctly — nothing populated it. A payload
        # key is data about the artifact; provenance is what succeed() carries forward and
        # what a gate reads.
        Provenance(agent=AGENT, pack_name=PACK_NAME, pack_version=PACK_VERSION,
                   sensitivity=(question.sensitivity,) if question.sensitivity else ()),
    )
    store.write(ci)
    emit("canonical_in", artifact=ci.id, kind="CanonicalInput")

    spec = succeed(
        ci, "Spec",
        {"kind": "session_question", "summary": summary,
         "options": list(question.options), "project": question.project,
         "branch": question.branch,
         # The EFFECTIVE reason (post-gate), not the claimed one — this is what bounds the
         # wait. `claimed_wait_reason` is kept beside it so an audit can see what was asked
         # for and that it was refused, rather than the refusal leaving no trace.
         "wait_reason": corroboration.reason,
         "claimed_wait_reason": corroboration.claimed,
         "sensitivity": question.sensitivity,
         # The correlation key, written ONCE and never revised (Primitive 4). Empty means
         # no thread was reserved, not that the question is unasked.
         "thread_ts": thread_ts,
         "work_item": question.work_item},
        agent=AGENT, pack_name=PACK_NAME, pack_version=PACK_VERSION,
    )
    store.write(spec)
    emit("wrote", artifact=spec.id, kind="Spec")

    # --- EMIT ------------------------------------------------------------------------
    # `update_ts` tells a transport to edit the reserved placeholder rather than post anew.
    # A transport that does not understand the key simply posts, which is the old behaviour.
    payload = {"id": spec.id, "title": f"{question.project} — how should this proceed?",
               "body": _render(summary, question.options), "summary": summary,
               "options": list(question.options), "project": question.project,
               "update_ts": thread_ts}
    try:
        detail = dict(transport(payload) or {})
    except Exception as exc:
        # The question is NOT lost: the Spec stands and is answerable elsewhere.
        return QuestionResult(posted=False, spec_id=spec.id, canonical_input_id=ci.id,
                              thread_ts=thread_ts or None,
                              reason=f"transport failed: {exc}")
    if not detail.get("ok"):
        return QuestionResult(posted=False, spec_id=spec.id, canonical_input_id=ci.id,
                              thread_ts=thread_ts or None,
                              reason=f"transport rejected: {detail}", detail=detail)

    # The reserved ts wins: it is what the Spec was persisted with, and the result must not
    # disagree with the store. An updated message echoes back the same ts anyway; a plain
    # post (no reserve) is the only case where the transport's own ts is the answer.
    return QuestionResult(posted=True, spec_id=spec.id, canonical_input_id=ci.id,
                          thread_ts=thread_ts or detail.get("ts"), detail=detail)


def _render(summary: str, options: Sequence[str]) -> str:
    lines = [summary, ""]
    lines += [f"  *{i+1}* — {o}" for i, o in enumerate(options)]
    lines.append("")
    lines.append("_Reply in this thread with just the number._")
    return "\n".join(lines)
