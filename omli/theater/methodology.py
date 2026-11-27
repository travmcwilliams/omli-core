"""Stage a methodology DEBATE for a data-science judgment call — grounded, gated, recorded.

Some decisions are not mechanical gates: *which signal picks k?*, *investigate or drop an
outlier?* Those cannot be a deterministic Rail rule, so they are staged here as a
convergence-gated debate instead. This module is the thin wiring that reuses the existing
theater machinery for that:

* the QUESTION is opaque pack DATA (``packs/theater_methodology.yaml``) — this module names
  no data-science concept (Primitive 1); it reads a question back as a mapping and drops the
  two stance blocks onto the two advocate seats, the same immutable-composition pattern as
  ``subjects.bind_project_seats`` (the published pack is never rewritten — Primitive 4);
* both seats are GROUNDED in the DS playbook corpus via the same per-seat live-retrieval
  provider the round pump already accepts (``round.ContextFn``), retrieved fresh each turn;
* the run itself is ``session.run_session`` unchanged — so the deterministic convergence gate
  (``predicate`` + ``convergence``) and the verdict-as-artifact (the terminal ``OutcomeRecord``)
  are REUSED, not reimplemented.

``question_for_atlas_node`` closes the loop back to Product 2: a Method Atlas judgment node
carries a ``meta.debate`` ref, and this resolves that ref to the question it names, so the
node can spawn its debate.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import yaml

from omli.theater.config import TheaterConfig, load_theater
from omli.theater.goal import Goal, GoalSource
from omli.theater.round import ContextFn
from omli.theater.session import SessionOutcome, run_session

# omli/theater/methodology.py -> parents[2] == repo root.
_REPO = Path(__file__).resolve().parents[2]
DEFAULT_METHODOLOGY_PACK = _REPO / "packs" / "theater_methodology.yaml"
DEFAULT_THEATER_PACK = _REPO / "packs" / "theater_negotiation.yaml"
DEFAULT_ATLAS = _REPO / "context" / "ds-atlas.yaml"

# How much retrieved grounding to hand a seat per turn. Kept short on purpose: the seat's
# system prompt already carries its stance, so a compact citation is enough to anchor it —
# and a bounded block keeps the offline echo backend's shared-token overlap high enough for
# the convergence gate to remain meaningful (Primitive 2 stays a real gate, not a formality).
_GROUND_CHARS = 200


@dataclass(frozen=True)
class MethodologyQuestion:
    """One judgment-call debate topic, read as opaque data from the methodology pack."""

    id: str
    text: str
    title: str = ""
    atlas_node: str = ""
    playbook_ref: str = ""
    method_a: str = ""
    system_a: str = ""
    method_b: str = ""
    system_b: str = ""

    @classmethod
    def from_block(cls, block: Mapping[str, Any]) -> "MethodologyQuestion":
        qid = str(block.get("id") or "").strip()
        if not qid:
            raise ValueError("a methodology question needs an id")
        text = str(block.get("text") or "").strip()
        if not text:
            raise ValueError(f"methodology question {qid!r} needs non-empty text")
        stance_a = dict(block.get("stance_a") or {})
        stance_b = dict(block.get("stance_b") or {})
        return cls(
            id=qid,
            text=text,
            title=str(block.get("title") or "").strip(),
            atlas_node=str(block.get("atlas_node") or "").strip(),
            playbook_ref=str(block.get("playbook_ref") or "").strip(),
            method_a=str(stance_a.get("method") or "").strip(),
            system_a=str(stance_a.get("system") or "").strip(),
            method_b=str(stance_b.get("method") or "").strip(),
            system_b=str(stance_b.get("system") or "").strip(),
        )


@dataclass(frozen=True)
class MethodologyPack:
    """The methodology pack: its convergence thresholds, stopping policy, and questions."""

    pack_id: str
    pack_version: str
    predicate: Mapping[str, float]
    policy: Mapping[str, Any]
    questions: Mapping[str, MethodologyQuestion]

    def question(self, question_id: str) -> Optional[MethodologyQuestion]:
        return self.questions.get(question_id)

    @property
    def max_rounds(self) -> Optional[int]:
        value = self.policy.get("max_rounds")
        return None if value is None else int(value)


def load_methodology(path: str | Path = DEFAULT_METHODOLOGY_PACK) -> MethodologyPack:
    """Load and structurally validate a methodology pack (data)."""
    p = Path(path)
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"methodology pack {p} must contain a mapping at top level")
    meta = data.get("metadata") or {}
    raw_questions = data.get("questions") or []
    if not isinstance(raw_questions, list) or not raw_questions:
        raise ValueError(f"methodology pack {p}: 'questions' must be a non-empty list")
    questions: dict[str, MethodologyQuestion] = {}
    for block in raw_questions:
        if not isinstance(block, Mapping):
            raise ValueError(f"methodology pack {p}: each question must be a mapping")
        q = MethodologyQuestion.from_block(block)
        questions[q.id] = q
    return MethodologyPack(
        pack_id=str(meta.get("pack_id") or "theater_methodology"),
        pack_version=str(meta.get("pack_version") or "0"),
        predicate=dict(data.get("predicate") or {}),
        policy=dict(data.get("policy") or {}),
        questions=questions,
    )


class MethodologyGoalSource:
    """A ``GoalSource`` (Primitive-3 seam) that yields one methodology question, once.

    Mirrors ``HumanGoalSource`` but stamps the question id into ``origin_source`` so every
    artifact of the debate traces back to the atlas-keyed question it answers.
    """

    def __init__(self, question: MethodologyQuestion, thresholds: Mapping[str, float]) -> None:
        self._question = question
        self._goal = Goal(
            text=question.text,
            success_criteria=dict(thresholds),
            origin_kind="human",
            origin_source=f"pack:theater_methodology#{question.id}",
        )
        self._emitted = False

    def next_goal(self, store: Any) -> Optional[Goal]:
        if self._emitted:
            return None
        self._emitted = True
        return self._goal


# Domain-free framing wrapper: the {stance} text and {method}/{peer} names are pack DATA,
# passed in at bind time, so core names no method. The seat argues one side of the question.
_ADVOCATE_SYSTEM = (
    "You are a data-science methodology advocate arguing that {method} is the better choice "
    "for this judgment call, against an advocate for {peer}. {stance} Ground every point in "
    "the CONTEXT FROM YOUR PROJECT (the DS playbook) provided each turn; if it does not cover "
    "a claim, say so rather than inventing."
)


def _advocate_seat(base_block: Mapping[str, Any], *, method: str, peer: str, stance: str) -> dict[str, Any]:
    """A seat reframed to argue for ``method`` (keeps the seat's model_id + prompt_template)."""
    block = dict(base_block)  # preserve model_id + prompt_template — the seat owns those
    block["system"] = _ADVOCATE_SYSTEM.format(method=method or "this method",
                                              peer=peer or "the other method",
                                              stance=stance)
    block["role"] = method or "advocate"     # stamped into every turn artifact -> provenance
    block["subject_kind"] = "methodology"
    block["subject_id"] = method
    block["subject_label"] = method
    return block


def bind_methodology_seats(cfg: TheaterConfig, question: MethodologyQuestion) -> TheaterConfig:
    """Return a new config with the two advocate seats bound to the question's stances.

    Same immutable-composition contract as ``bind_project_seats``: a NEW config is returned,
    the published pack is never rewritten (P4), and the Mind is never bound (it stays
    structurally impartial, P2). Every stance/method string comes from the pack (P1).
    """
    participants: dict[str, Any] = {
        k: (dict(v) if isinstance(v, Mapping) else v) for k, v in cfg.participants.items()
    }
    participants["agent_a"] = _advocate_seat(
        cfg.participant("agent_a"), method=question.method_a,
        peer=question.method_b, stance=question.system_a)
    participants["agent_b"] = _advocate_seat(
        cfg.participant("agent_b"), method=question.method_b,
        peer=question.method_a, stance=question.system_b)
    raw = {**dict(cfg.raw), "participants": participants}
    return replace(cfg, participants=participants, raw=raw)


def playbook_provider(root: str | Path = _REPO) -> ContextFn:
    """A per-turn live-retrieval provider over the committed DS playbook corpus.

    Reuses the stdlib TF-IDF index (``omli.mindmap.retrieve``), which already indexes
    ``notebooks/ds_methodology_playbook.md`` + ``notebooks/playbook/*.md`` (S4). Fails soft:
    any retrieval error yields empty grounding rather than crashing a turn (Primitive 2 —
    retrieval is a deterministic pre-step, never inside the model call).
    """
    base = Path(root)

    def provide(query: str) -> str:
        try:
            from omli.mindmap.retrieve import retrieve
            snips = retrieve(query, k=2, root=base)
        except Exception:
            return ""
        parts = [f"[{s.get('title', '')}] {s.get('snippet', '')}"
                 for s in snips if s.get("snippet")]
        text = " ".join(parts).strip()
        return text[:_GROUND_CHARS]

    return provide


def run_methodology_debate(
    question: MethodologyQuestion,
    *,
    store: Any,
    registry: Any,
    providers: Any = None,
    bus: Any = None,
    theater_pack: str | Path = DEFAULT_THEATER_PACK,
    methodology_pack: Optional[MethodologyPack] = None,
    root: str | Path = _REPO,
    max_rounds: Optional[int] = None,
    session_id: Optional[str] = None,
) -> SessionOutcome:
    """Run one methodology debate to convergence, REUSING the theater session end-to-end.

    Loads the base theater pack (for the Mind + the turn pump + the seats' model_ids), binds
    the two advocate seats to the question's stances, grounds both seats in the playbook, and
    calls ``run_session`` — so convergence (the deterministic gate) and the verdict artifact
    are the existing machinery, not a reimplementation.
    """
    mpack = methodology_pack if methodology_pack is not None else load_methodology()
    cfg = load_theater(theater_pack)
    bound = bind_methodology_seats(cfg, question)
    thresholds = dict(mpack.predicate) if mpack.predicate else dict(cfg.predicate)
    goal_source: GoalSource = MethodologyGoalSource(question, thresholds)
    provider = playbook_provider(root)
    bound_rounds = max_rounds if max_rounds is not None else mpack.max_rounds
    return run_session(
        bound, store,
        registry=registry, goal_source=goal_source,
        session_id=session_id or f"methodology-{question.id}",
        providers=providers, bus=bus, max_rounds=bound_rounds,
        context_a=provider, context_b=provider,
    )


def _atlas_node_debate_ref(node_id: str, *, atlas_path: str | Path = DEFAULT_ATLAS) -> str:
    """Build the atlas board and read the ``meta.debate`` ref off the named node ('' if none).

    Reads the BUILT board node (not the raw file) so this proves the ref rides the node the
    UI renders — the reachability contract 'a judgment node spawns its debate'.
    """
    from omli.mindmap.ds_atlas import build_ds_atlas, load_atlas
    res = build_ds_atlas(load_atlas(atlas_path), repo_root=_REPO)
    for node in res["map"]["nodes"]:
        if node.get("id") == node_id:
            return str((node.get("meta") or {}).get("debate") or "").strip()
    return ""


def question_for_atlas_node(
    node_id: str,
    *,
    atlas_path: str | Path = DEFAULT_ATLAS,
    pack: Optional[MethodologyPack] = None,
) -> Optional[MethodologyQuestion]:
    """Resolve a Method Atlas node id to the methodology question its ``meta.debate`` names.

    This is the reachable path from Product 2 (the Atlas) to Product 2's debate: the node
    carries ``meta.debate: <question-id>``; this returns the matching question, or None.
    """
    ref = _atlas_node_debate_ref(node_id, atlas_path=atlas_path)
    if not ref:
        return None
    mpack = pack if pack is not None else load_methodology()
    return mpack.question(ref)
