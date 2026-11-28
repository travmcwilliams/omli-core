"""Pure diff + attribution for mind-map saves.

``diff_maps`` turns "previous board vs. incoming board" into a list of edit ops
(who changed which node/edge, and how much). ``apply_attribution`` stamps the
per-node attribution summary back onto the (frozen) nodes as ``meta`` so the
canvas can highlight "edited by X". Both are pure and clock-free — the caller
supplies the actor and timestamp — so they are trivially unit-testable.
"""

from __future__ import annotations

import dataclasses
import difflib
from typing import Any, Optional

from omli.mindmap.models import MindMap


def _by_id(items) -> dict:
    return {it.id: it for it in items}


def _text_change(before: str, after: str) -> int:
    """Characters changed between two strings (insertions/deletions/replacements)."""
    sm = difflib.SequenceMatcher(None, before, after)
    changed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            changed += max(i2 - i1, j2 - j1)
    return changed


def diff_maps(prev: Optional[MindMap], nxt: MindMap, *,
              actor_uid: str, actor_name: str) -> list[dict[str, Any]]:
    """Edit ops describing how ``nxt`` differs from ``prev`` (None = brand new map)."""
    ops: list[dict[str, Any]] = []

    def emit(op: str, **kw: Any) -> None:
        ops.append({"op": op, "actor_uid": actor_uid, "actor_name": actor_name, **kw})

    prev_nodes = _by_id(prev.nodes) if prev else {}
    next_nodes = _by_id(nxt.nodes)
    for nid, node in next_nodes.items():
        old = prev_nodes.get(nid)
        if old is None:
            emit("add_node", node_id=nid, magnitude=float(len(node.text)), detail=node.text[:80])
            continue
        if old.text != node.text:
            emit("edit_text", node_id=nid, magnitude=float(_text_change(old.text, node.text)),
                 detail=node.text[:80])
        if (old.x, old.y) != (node.x, node.y):
            dist = ((old.x - node.x) ** 2 + (old.y - node.y) ** 2) ** 0.5
            emit("move_node", node_id=nid, magnitude=round(float(dist), 2), detail="")
    for nid, old in prev_nodes.items():
        if nid not in next_nodes:
            emit("delete_node", node_id=nid, magnitude=0.0, detail=old.text[:80])

    prev_edges = _by_id(prev.edges) if prev else {}
    next_edges = _by_id(nxt.edges)
    for eid, edge in next_edges.items():
        old = prev_edges.get(eid)
        if old is None:
            emit("add_edge", edge_id=eid, magnitude=1.0, detail=f"{edge.source}->{edge.target}")
        elif (old.relation, old.label, old.source, old.target) != \
                (edge.relation, edge.label, edge.source, edge.target):
            emit("edit_edge", edge_id=eid, magnitude=1.0, detail=edge.relation)
    for eid in prev_edges:
        if eid not in next_edges:
            emit("delete_edge", edge_id=eid, magnitude=0.0, detail="")

    prev_strokes = _by_id(prev.strokes) if prev else {}
    next_strokes = _by_id(nxt.strokes)
    for sid, stroke in next_strokes.items():
        old = prev_strokes.get(sid)
        if old is None:
            emit("add_stroke", stroke_id=sid, magnitude=float(len(stroke.points)),
                 detail=stroke.mode)
            continue
        if (old.mode, old.color, old.width, old.opacity, old.hardness, old.clip,
                old.layer, old.points) != (stroke.mode, stroke.color, stroke.width,
                                           stroke.opacity, stroke.hardness,
                                           stroke.clip, stroke.layer,
                                           stroke.points):
            emit("edit_stroke", stroke_id=sid,
                 magnitude=float(abs(len(stroke.points) - len(old.points))),
                 detail=stroke.mode)
    for sid, old in prev_strokes.items():
        if sid not in next_strokes:
            emit("delete_stroke", stroke_id=sid, magnitude=0.0, detail=old.mode)

    prev_covers = _by_id(prev.covers) if prev else {}
    next_covers = _by_id(nxt.covers)
    for cid, cover in next_covers.items():
        old = prev_covers.get(cid)
        if old is None:
            emit("add_cover", cover_id=cid, magnitude=1.0, detail=cover.target)
        elif (old.target, old.fill, old.photo, old.order) != (
                cover.target, cover.fill, cover.photo, cover.order):
            emit("edit_cover", cover_id=cid, magnitude=1.0, detail=cover.target)
    for cid, old in prev_covers.items():
        if cid not in next_covers:
            emit("delete_cover", cover_id=cid, magnitude=0.0, detail=old.target)

    return ops


def apply_attribution(graph: MindMap, ops: list[dict[str, Any]],
                      prior_nodes: dict[str, dict], actor_name: str, at: str) -> MindMap:
    """Return a copy of ``graph`` with each node's ``meta`` carrying attribution.

    Nodes touched by ``ops`` get this save's actor/time and an incremented count
    (prior count from ``prior_nodes`` + ops touching the node); untouched nodes keep
    the prior summary so attribution survives reloads even if the client dropped meta.
    """
    touched: dict[str, int] = {}
    for op in ops:
        nid = op.get("node_id")
        if nid:
            touched[nid] = touched.get(nid, 0) + 1

    new_nodes = []
    for node in graph.nodes:
        nid = node.id
        if nid in touched:
            prior_count = int((prior_nodes.get(nid) or {}).get("edit_count", 0))
            meta = {**node.meta, "last_editor": actor_name, "last_edited_at": at,
                    "edit_count": prior_count + touched[nid]}
            new_nodes.append(dataclasses.replace(node, meta=meta))
        elif nid in prior_nodes:
            p = prior_nodes[nid]
            meta = {**node.meta, "last_editor": p.get("last_editor", ""),
                    "last_edited_at": p.get("last_edited_at", ""),
                    "edit_count": int(p.get("edit_count", 0))}
            new_nodes.append(dataclasses.replace(node, meta=meta))
        else:
            new_nodes.append(node)
    return dataclasses.replace(graph, nodes=tuple(new_nodes))
