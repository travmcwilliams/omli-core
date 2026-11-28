"""One negotiation round = one gated pass through the artifact chain.

The five canonical artifacts map cleanly onto the participants, so each is a clean,
single-speaker, embedding-ready training chunk:

    CanonicalInput   the round request (goal + round index, linked to the prior round)
    Spec             the Mind's framing for this round            (speaker = mind)
    DecisionRecord   Agent A's turn                                (speaker = A)
    WorkResult       Agent B's turn + the convergence metrics      (speaker = B)
    OutcomeRecord    the Mind's verdict, only once converged       (speaker = mind)

A deterministic PreGate guards the round before any model runs; each model turn is
PostGate-validated before it becomes an artifact; and the deterministic convergence gate —
not the Mind — decides whether the terminal OutcomeRecord is written (Primitive 2). Every
turn artifact carries the speaker's ``ModelRef`` in provenance, and links back to its
predecessor, so hierarchy (session -> round -> turn) and model identity are both free
(Primitives 3 & 4). Domain-free: agents, prompts and thresholds all come from the pack.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence, Tuple

from omli.artifacts.provenance import ModelRef, Provenance
from omli.artifacts.schema import Artifact, succeed
from omli.gates.post import PostGate
from omli.gates.pre import PreGate
from omli.models.provider import ProviderTable
from omli.models.registry import ModelEntry
from omli.theater.config import TheaterConfig
from omli.theater.convergence import assess_convergence
from omli.theater.goal import Goal
from omli.theater.mediator import Mediator
from omli.theater.speak import build_messages, speak

_AGENT = "Theater"

# Pack participant blocks may override these prompt templates ({goal}, {frame}, {peer}).
_DEFAULT_A_PROMPT = (
    "Shared goal:\n{goal}\n\nMediator framing:\n{frame}\n\n"
    "State your position toward the goal in 2-4 sentences. Be concrete and move toward agreement."
)
_DEFAULT_B_PROMPT = (
    "Shared goal:\n{goal}\n\nMediator framing:\n{frame}\n\nThe other party said:\n{peer}\n\n"
    "Respond toward the goal in 2-4 sentences: where you agree, where you differ, and your next step."
)


def _fill(template: str, **fields: Any) -> str:
    out = template
    for key, value in fields.items():
        out = out.replace("{" + key + "}", str(value))
    return out


# A per-seat live-retrieval provider: given a query, return grounding text for that seat's
# subject (e.g. its project's corpus). Optional — when absent the turn runs exactly as before.
ContextFn = Callable[[str], str]


def _ground(provider: Optional[ContextFn], query: str) -> str:
    """A retrieved grounding block to prepend to a seat's prompt, or '' when there's none.

    Deterministic pre-step (Primitive 2): retrieval happens BEFORE the model turn, never
    inside it. A provider that errors degrades to no grounding rather than crashing the turn.
    """
    if provider is None:
        return ""
    try:
        text = (provider(query) or "").strip()
    except Exception:
        return ""
    if not text:
        return ""
    return f"CONTEXT FROM YOUR PROJECT (retrieved live — ground your points in this):\n{text}\n\n"


def session_history(store: Any, session_id: str) -> list[Tuple[str, str]]:
    """Reconstruct the (speaker, text) transcript for a session from the store alone."""
    history: list[Tuple[str, str]] = []
    for art in store.all():
        payload = art.payload
        if payload.get("session_id") != session_id:
            continue
        speaker = payload.get("speaker")
        content = payload.get("content")
        if speaker and isinstance(content, str) and content.strip():
            history.append((str(speaker), content))
    return history


def _safe_turn(
    call: Callable[[], Tuple[str, ModelRef]],
) -> Tuple[str, Optional[ModelRef], Optional[str]]:
    """Run a model turn, turning a transport failure into recorded data, not a crash."""
    try:
        text, ref = call()
        return text, ref, None
    except Exception as exc:  # ModelError and friends: a failed turn is data.
        return "", None, f"{type(exc).__name__}: {exc}"


def run_round(
    cfg: TheaterConfig,
    store: Any,
    *,
    mediator: Mediator,
    agent_a: ModelEntry,
    agent_b: ModelEntry,
    providers: ProviderTable,
    registry_version: str,
    goal: Goal,
    session_id: str,
    round_index: int,
    last: Optional[Artifact],
    bus: Any = None,
    context_a: Optional[ContextFn] = None,
    context_b: Optional[ContextFn] = None,
) -> Artifact:
    """Run one negotiation round and return its WorkResult (the artifact the predicate reads).

    ``context_a`` / ``context_b`` are optional per-seat live-retrieval providers: when a seat
    represents a project, its provider grounds that seat's turn in the project's own corpus,
    retrieved fresh each round. Absent, the round is identical to the un-grounded negotiation.
    """

    def emit(name: str, **payload: Any) -> None:
        if bus is not None:
            bus.emit(name, payload)

    pack, ver = cfg.pack_id, cfg.pack_version
    a_block = cfg.participant("agent_a")
    b_block = cfg.participant("agent_b")
    a_prompt_t = str(a_block.get("prompt_template", _DEFAULT_A_PROMPT))
    b_prompt_t = str(b_block.get("prompt_template", _DEFAULT_B_PROMPT))

    # 1) Round request — a fresh CanonicalInput linked back to the prior round (cross-round
    #    chaining lives in provenance, since the 5-kind chain itself cannot loop).
    preds = (last.id,) if last is not None else ()
    req = Artifact(
        kind="CanonicalInput",
        payload={
            "session_id": session_id,
            "round": round_index,
            "intent": "mediated_negotiation",
            "goal_id": goal.id,
            "goal_text": goal.text,
            "goal_origin": goal.origin_kind,
            "parent_goal_id": goal.parent_goal_id,
        },
        provenance=Provenance(
            agent=_AGENT, pack_name=pack, pack_version=ver, predecessor_ids=preds
        ),
    )
    store.write(req)
    emit("canonical_in", artifact=req.id, session=session_id, round=round_index)

    # 2) PRE-GATE — never run a model on an empty/out-of-scope request.
    pre = PreGate().check(req)
    emit("pre_gate", artifact=req.id, passed=pre.passed)
    if not pre.passed:
        emit("blocked_pre", artifact=req.id, reason=pre.reason)
        return _open_workresult(
            store, req, session_id, round_index, goal, pack, ver,
            speaker="B", content="", model_ref=None,
            convergence=assess_convergence("", "", n_rounds=round_index + 1, thresholds=goal.success_criteria),
            turn_error=f"pre_gate: {pre.reason}", emit=emit,
        )
    sensitivity = list(pre.tags)

    history = session_history(store, session_id)

    # 3) Spec — the Mind frames the round (its turn). Model call, post-gated.
    frame_text, frame_ref, frame_err = _safe_turn(lambda: mediator.frame(goal.text, history))
    frame_text = frame_text or "(mediator unavailable; proceed toward the goal)"
    _post_gate(frame_text, emit, "mind_frame")
    spec = succeed(
        req, "Spec",
        {
            "session_id": session_id, "round": round_index, "scope": "in-scope",
            "speaker": "mind", "role": "mediator", "content": frame_text,
            "goal_id": goal.id, "turn_error": frame_err, "sensitivity_tags": sensitivity,
        },
        agent=_AGENT, pack_name=pack, pack_version=ver, model_ref=frame_ref,
    )
    store.write(spec)
    emit("turn", artifact=spec.id, speaker="mind", role="mediator", round=round_index, text=frame_text)

    # 4) DecisionRecord — Agent A speaks (grounded live in its project's corpus if bound).
    a_ground = _ground(context_a, f"{goal.text}\n{frame_text}")
    a_messages = build_messages(
        str(a_block.get("system", "")), history,
        a_ground + _fill(a_prompt_t, goal=goal.text, frame=frame_text),
    )
    a_text, a_ref, a_err = _safe_turn(
        lambda: _as_text(speak(agent_a, providers, a_messages, registry_version=registry_version))
    )
    _post_gate(a_text, emit, "agent_a")
    decision = succeed(
        spec, "DecisionRecord",
        {
            "session_id": session_id, "round": round_index,
            "speaker": "A", "role": str(a_block.get("role", "party_a")),
            "content": a_text, "goal_id": goal.id, "turn_error": a_err,
            "sensitivity_tags": sensitivity,
        },
        agent=_AGENT, pack_name=pack, pack_version=ver, model_ref=a_ref,
    )
    store.write(decision)
    emit("turn", artifact=decision.id, speaker="A", role=str(a_block.get("role", "party_a")),
         round=round_index, text=a_text)

    # 5) WorkResult — Agent B speaks (grounded live in its project's corpus if bound); then
    #    the deterministic convergence gate measures.
    b_ground = _ground(context_b, f"{goal.text}\n{frame_text}\n{a_text}")
    b_messages = build_messages(
        str(b_block.get("system", "")), history,
        b_ground + _fill(b_prompt_t, goal=goal.text, frame=frame_text, peer=a_text),
    )
    b_text, b_ref, b_err = _safe_turn(
        lambda: _as_text(speak(agent_b, providers, b_messages, registry_version=registry_version))
    )
    _post_gate(b_text, emit, "agent_b")
    convergence = assess_convergence(
        a_text, b_text, n_rounds=round_index + 1, thresholds=goal.success_criteria
    )
    emit("turn", artifact=None, speaker="B", role=str(b_block.get("role", "party_b")),
         round=round_index, text=b_text)
    emit("convergence", round=round_index, **convergence)

    return _open_workresult(
        store, decision, session_id, round_index, goal, pack, ver,
        speaker="B", content=b_text, model_ref=b_ref,
        convergence=convergence, turn_error=b_err, emit=emit,
        mediator=mediator, history=history + [("A", a_text), ("B", b_text)],
        b_role=str(b_block.get("role", "party_b")), sensitivity=sensitivity,
    )


def _as_text(pair: Tuple[Any, ModelRef]) -> Tuple[str, ModelRef]:
    response, ref = pair
    return response.text.strip(), ref


def _post_gate(text: str, emit: Callable[..., None], stage: str) -> None:
    result = PostGate().check({"content": text}, required_fields=("content",))
    emit("post_gate", stage=stage, passed=result.passed, reason=result.reason)


def _open_workresult(
    store: Any,
    predecessor: Artifact,
    session_id: str,
    round_index: int,
    goal: Goal,
    pack: str,
    ver: str,
    *,
    speaker: str,
    content: str,
    model_ref: Optional[ModelRef],
    convergence: dict,
    turn_error: Optional[str],
    emit: Callable[..., None],
    mediator: Optional[Mediator] = None,
    history: Optional[Sequence[Tuple[str, str]]] = None,
    b_role: str = "party_b",
    sensitivity: Optional[list] = None,
) -> Artifact:
    """Write the round's WorkResult and, only if the gate says converged, the OutcomeRecord."""
    work = succeed(
        predecessor, "WorkResult",
        {
            "session_id": session_id, "round": round_index,
            "speaker": speaker, "role": b_role, "content": content,
            "goal_id": goal.id, "convergence": convergence,
            "turn_error": turn_error, "sensitivity_tags": sensitivity or [],
        },
        agent=_AGENT, pack_name=pack, pack_version=ver, model_ref=model_ref,
    )
    store.write(work)
    emit("wrote", artifact=work.id, kind="WorkResult", converged=convergence["converged"])

    if convergence["converged"] and mediator is not None and history is not None:
        verdict_text, verdict_ref, _err = _safe_turn(
            lambda: mediator.verdict(goal.text, history, convergence)
        )
        verdict_text = verdict_text or "(converged)"
        out = succeed(
            work, "OutcomeRecord",
            {
                "session_id": session_id, "status": "converged",
                "speaker": "mind", "role": "verdict", "content": verdict_text,
                "verdict": verdict_text, "goal_id": goal.id, "goal_text": goal.text,
                "convergence": convergence,
            },
            agent=_AGENT, pack_name=pack, pack_version=ver, model_ref=verdict_ref,
        )
        store.write(out)
        emit("shipped", artifact=out.id, kind="OutcomeRecord", status="converged", text=verdict_text)
    return work
