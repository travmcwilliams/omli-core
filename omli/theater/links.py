"""Context routing — turn the captured corpus into a graph, not a flat pile.

Every turn artifact becomes a node; typed ``MindEdge``s connect it to related turns so the
data is "related" and ready for an eventual metadata-filtered vector retrieval. Two kinds of
edge are produced:

* flow edges — a turn links back to its predecessor turn (``dependency``), giving the
  session -> round -> turn hierarchy a visible spine;
* affinity edges — a turn links to the most lexically similar *earlier* turn, typed by how
  much they overlap and whether the same party spoke (``elaboration`` / ``association`` /
  ``context``), or ``contradiction`` when the two parties are far apart in a round.

Across sessions, ``lineage_edges`` connects a verdict to the goal it seeded (``dependency``),
so a chain of agent-emitted goals is one connected graph. The board is a derived view —
rebuildable from the store at any time — persisted via the existing mindmap store so the
split-screen UI can render it with the same typed-link styling as the mindmap canvas.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from omli.mindmap.models import MindEdge, MindMap, MindNode

_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{2,}")
# Lane per speaker so the board reads left-to-right by round, top-to-bottom by party.
_LANE = {"mind": 0.0, "A": 160.0, "B": 320.0, "verdict": 480.0}
_PREVIEW = 140

# Relation thresholds (lexical Jaccard). Tuned for short turns; structural only.
_HIGH = 0.34
_LOW = 0.08


def _tokens(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text or "")}


def _jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _relation(a_speaker: str, b_speaker: str, score: float, same_round: bool) -> str:
    """Type an affinity edge from overlap + who spoke (deterministic, structural)."""
    if same_round and {a_speaker, b_speaker} == {"A", "B"} and score < _LOW:
        return "contradiction"
    if score >= _HIGH:
        return "elaboration" if a_speaker == b_speaker else "association"
    return "context"


def _turn_nodes(store: Any, session_id: str) -> list[dict[str, Any]]:
    """Every turn of a session as a lightweight dict, in write order."""
    turns: list[dict[str, Any]] = []
    for art in store.all():
        p = art.payload
        if p.get("session_id") != session_id:
            continue
        speaker = p.get("speaker")
        content = p.get("content")
        if not speaker or not isinstance(content, str) or not content.strip():
            continue
        lane = "verdict" if p.get("role") == "verdict" else str(speaker)
        turns.append(
            {
                "id": art.id,
                "speaker": str(speaker),
                "lane": lane,
                "round": int(p.get("round", 0)),
                "text": content.strip(),
                "kind": art.kind,
                "role": str(p.get("role", "")),
                "preds": tuple(art.provenance.predecessor_ids),
            }
        )
    return turns


def build_context_board(store: Any, session_id: str, *, name: str = "") -> MindMap:
    """Derive the typed context-routing graph for one session as a MindMap board."""
    turns = _turn_nodes(store, session_id)
    ids = {t["id"] for t in turns}
    nodes: list[MindNode] = []
    for t in turns:
        text = t["text"]
        preview = text[:_PREVIEW] + ("…" if len(text) > _PREVIEW else "")
        nodes.append(
            MindNode(
                id=t["id"],
                text=preview,
                x=float(t["round"]) * 320.0,
                y=_LANE.get(t["lane"], 240.0),
                kind="note",
                glyph=t["speaker"],
                meta={"speaker": t["speaker"], "role": t["role"],
                      "round": t["round"], "artifact_kind": t["kind"]},
            )
        )

    edges: list[MindEdge] = []
    e = 0
    for i, t in enumerate(turns):
        # Flow edge: link back to a predecessor that is itself a turn node.
        for pid in t["preds"]:
            if pid in ids:
                edges.append(MindEdge(id=f"f{e}", source=pid, target=t["id"],
                                      relation="dependency", label="flow"))
                e += 1
        # Affinity edge: most similar earlier turn.
        best_j, best_score = -1, 0.0
        for j in range(i):
            score = _jaccard(t["text"], turns[j]["text"])
            if score > best_score:
                best_j, best_score = j, score
        if best_j >= 0 and best_score > 0.0:
            other = turns[best_j]
            rel = _relation(t["speaker"], other["speaker"], best_score,
                            same_round=t["round"] == other["round"])
            edges.append(MindEdge(id=f"a{e}", source=other["id"], target=t["id"],
                                  relation=rel, label=f"{best_score:.2f}"))
            e += 1

    return MindMap(
        id=f"theater-{session_id}",
        name=name or f"Theater: {session_id}",
        nodes=tuple(nodes),
        edges=tuple(edges),
        notes="Derived context-routing graph for a negotiation session.",
    )


def lineage_edges(store: Any) -> list[MindEdge]:
    """Cross-session edges: a verdict (OutcomeRecord) -> the round it seeded (dependency).

    A new session's first CanonicalInput links back (via provenance) to the prior session's
    OutcomeRecord; surfacing that as an edge makes a chain of agent-emitted goals one graph.
    """
    outcome_ids = {a.id for a in store.by_kind("OutcomeRecord")}
    edges: list[MindEdge] = []
    e = 0
    for art in store.by_kind("CanonicalInput"):
        for pid in art.provenance.predecessor_ids:
            if pid in outcome_ids:
                edges.append(MindEdge(id=f"l{e}", source=pid, target=art.id,
                                      relation="dependency", label="seeds"))
                e += 1
    return edges


def save_board(board: MindMap) -> str:
    """Persist a derived board via the mindmap store; returns its id. Import is lazy so the
    headless data factory never requires the viz/mindmap persistence path."""
    from omli.mindmap.store import save_map

    return save_map(board)


def board_to_dict(board: MindMap) -> dict[str, Any]:
    """Serialize a board without persisting (for SSE / inspection)."""
    return board.to_dict()


def context_board(
    store: Any, session_id: str, *, persist: bool = False, name: str = ""
) -> Optional[str]:
    """Build (and optionally persist) the session's context board; returns the board id."""
    board = build_context_board(store, session_id, name=name)
    if persist:
        return save_board(board)
    return board.id
