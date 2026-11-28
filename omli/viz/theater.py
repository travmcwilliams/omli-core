"""Live feed for the negotiation theater — the split-screen's data source.

The headless data factory (``omli.theater``) is the real product; this module is the
read-only observation surface. It runs one negotiation on a worker thread, subscribes to
its EventBus, and drains turn / convergence / verdict events through a queue so the server
can flush each one to the browser over SSE — exactly the pattern in ``omli.viz.converse``.

Capture is primary: the session writes its embedding-ready corpus whether or not a browser
is connected. The UI just watches. At the end the derived context-routing board is emitted
so the centre spine can render the typed-link graph with the mindmap styling.
"""

from __future__ import annotations

import queue
import threading
from pathlib import Path
from typing import Any, Iterator, Optional

from omli.artifacts.store import ArtifactStore
from omli.events.bus import EventBus
from omli.models.registry import load_registry
from omli.theater.agents import derive_config, load_roster
from omli.theater.config import load_theater
from omli.theater.goal import HumanGoalSource
from omli.theater.links import build_context_board
from omli.theater.session import run_session
from omli.theater.subjects import bind_project_seats

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PACK = _ROOT / "packs" / "theater_negotiation.yaml"
_ROSTER = _ROOT / "packs" / "theater_agents.yaml"
_REGISTRIES = {
    "echo": _ROOT / "packs" / "model_registry.theater.yaml",
    "ollama": _ROOT / "packs" / "model_registry.theater.ollama.yaml",
}
MAX_ROUNDS = 12  # clamp so a runaway page cannot burn unbounded model calls


def _retrieval_provider(path: Optional[str]):
    """A live per-turn grounding provider over one project's own corpus, or None.

    Reuses the stdlib TF-IDF index (``omli.mindmap.retrieve``) rooted at the project's
    directory, so each turn is anchored in that project's docs/artifacts — no new dependency.
    Fails soft: any retrieval error yields empty grounding rather than crashing the turn."""
    if not path:
        return None
    root = Path(path)

    def provide(query: str) -> str:
        try:
            from omli.mindmap.retrieve import retrieve
            snips = retrieve(query, k=3, root=root)
        except Exception:
            return ""
        return "\n".join(f"- [{s.get('title', '')}] {s.get('snippet', '')}"
                         for s in snips if s.get("snippet"))

    return provide


def _view(name: str, payload: dict) -> Optional[dict]:
    """Map an internal bus event to a clean UI event; drop the rest (trace noise)."""
    if name == "turn":
        return {
            "type": "turn",
            "speaker": payload.get("speaker"),
            "role": payload.get("role"),
            "round": payload.get("round"),
            "text": payload.get("text", ""),
        }
    if name == "convergence":
        return {
            "type": "convergence",
            "round": payload.get("round"),
            "agreement": payload.get("agreement"),
            "converged": payload.get("converged"),
        }
    if name == "shipped":
        return {"type": "verdict", "text": payload.get("text", "")}
    return None


def theater_stream(
    goal: str,
    *,
    backend: str = "echo",
    rounds: int = 6,
    session_id: str = "live",
    agent_a: str = "",
    agent_b: str = "",
    project_a: str = "",
    path_a: str = "",
    project_b: str = "",
    path_b: str = "",
) -> Iterator[dict]:
    """Yield UI events as one mediated negotiation runs to convergence or the round bound.

    ``agent_a`` / ``agent_b`` are optional persona ids from ``packs/theater_agents.yaml``;
    when set, that persona is composed onto the matching advocate seat for this run (the
    published pack is never edited). The Mind is never swapped — it stays impartial.

    ``project_a`` / ``project_b`` (with their working-dir ``path_a`` / ``path_b``) optionally
    bind a seat to a PROJECT: the seat argues *as* that project's agent, grounded live each
    turn by retrieval over the project's own corpus. This is the "projects debate each other"
    mode — the Mind still mediates. A project binding reframes the seat after any persona pick.

    Events: ``start``, ``turn`` (mind/A/B), ``convergence``, ``verdict``, ``board``,
    ``complete`` (and ``error``). The pump runs on a worker thread; this generator drains
    its queue so the server can stream each event live.
    """
    rounds = max(1, min(MAX_ROUNDS, int(rounds)))
    registry_path = _REGISTRIES.get(backend, _REGISTRIES["echo"])
    q: "queue.Queue[dict | None]" = queue.Queue()

    def worker() -> None:
        try:
            cfg = load_theater(_DEFAULT_PACK)
            if agent_a or agent_b:
                roster = load_roster(_ROSTER)
                cfg = derive_config(cfg, roster, agent_a=agent_a or None,
                                    agent_b=agent_b or None)
            if project_a or project_b:
                cfg = bind_project_seats(cfg, project_a=project_a or None,
                                         project_b=project_b or None)
            # Live grounding providers: only for a seat actually bound to a project.
            context_a = _retrieval_provider(path_a) if project_a else None
            context_b = _retrieval_provider(path_b) if project_b else None
            registry = load_registry(registry_path)
            store = ArtifactStore()
            bus = EventBus()

            def on_event(ev: Any) -> None:
                view = _view(ev.name, dict(ev.payload))
                if view is not None:
                    q.put(view)

            bus.subscribe(on_event)
            goal_text = (goal or "").strip() or cfg.goal_text
            source = HumanGoalSource(goal_text, cfg.predicate, source="ui")
            result = run_session(
                cfg, store, registry=registry, goal_source=source,
                session_id=session_id, bus=bus, max_rounds=rounds,
                context_a=context_a, context_b=context_b,
            )
            board = build_context_board(store, session_id)
            q.put({"type": "board", **board.to_dict()})
            q.put({
                "type": "complete",
                "rounds": result.rounds,
                "converged": result.converged,
                "reason": result.stopped_reason,
                "turns": len(store),
            })
        except Exception as exc:  # never let the worker die silently
            q.put({"type": "error", "text": f"({type(exc).__name__}: {exc})"})
        finally:
            q.put(None)

    yield {"type": "start", "goal": (goal or "").strip(), "backend": backend, "rounds": rounds,
           "agent_a": agent_a, "agent_b": agent_b, "project_a": project_a, "project_b": project_b}
    threading.Thread(target=worker, daemon=True).start()
    while True:
        ev = q.get()
        if ev is None:
            break
        yield ev


def methodology_stream(
    *,
    question_id: str = "",
    node_id: str = "",
    backend: str = "echo",
) -> Iterator[dict]:
    """Yield UI events as one grounded, convergence-gated METHODOLOGY debate runs.

    Reachability surface for the Method Atlas: given a methodology-pack ``question_id`` OR an
    Atlas ``node_id`` (whose ``meta.debate`` names the question), stage the debate — two
    playbook-grounded seats + the Mind — reusing ``run_methodology_debate`` (so convergence
    and the verdict artifact are the existing machinery). Same event vocabulary as
    ``theater_stream`` (``start`` / ``turn`` / ``convergence`` / ``verdict`` / ``complete``).
    """
    from omli.models.registry import load_registry
    from omli.theater.methodology import (
        load_methodology, question_for_atlas_node, run_methodology_debate,
    )

    registry_path = _REGISTRIES.get(backend, _REGISTRIES["echo"])
    q: "queue.Queue[dict | None]" = queue.Queue()

    def worker() -> None:
        try:
            mpack = load_methodology()
            question = None
            if question_id:
                question = mpack.question(question_id)
            elif node_id:
                question = question_for_atlas_node(node_id, pack=mpack)
            if question is None:
                q.put({"type": "error", "text": "(no methodology question for that id/node)"})
                return
            registry = load_registry(registry_path)
            store = ArtifactStore()
            bus = EventBus()

            def on_event(ev: Any) -> None:
                view = _view(ev.name, dict(ev.payload))
                if view is not None:
                    q.put(view)

            bus.subscribe(on_event)
            result = run_methodology_debate(
                question, store=store, registry=registry,
                methodology_pack=mpack, bus=bus,
            )
            q.put({
                "type": "complete",
                "question": question.id,
                "rounds": result.rounds,
                "converged": result.converged,
                "reason": result.stopped_reason,
                "turns": len(store),
            })
        except Exception as exc:
            q.put({"type": "error", "text": f"({type(exc).__name__}: {exc})"})
        finally:
            q.put(None)

    yield {"type": "start", "mode": "methodology",
           "question_id": question_id, "node_id": node_id, "backend": backend}
    threading.Thread(target=worker, daemon=True).start()
    while True:
        ev = q.get()
        if ev is None:
            break
        yield ev
