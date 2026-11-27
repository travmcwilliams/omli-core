"""Render an authored *concept atlas* as a mind-map board (design-time, offline-first).

Sibling to ``omli.mindmap.self_model``. Where ``self_model`` arranges a doctrine
spine and crawls a project's real modules under it, this lays out an authored
**concept graph** — a set of topic AREAS across a row, their sub-CONCEPTS stacked
underneath, and the authored **typed edges** (depends-on / contradiction /
elaboration / context) between concepts.

The atlas is pure DATA (see ``context/ds-atlas.yaml``): a root, a list of ``areas``,
a list of ``concepts`` (each naming the ``column`` area it sits under), and a list of
``edges`` with a ``relation``. This module NAMES NONE OF IT (Primitive 1) — it only
lays out whatever atlas dict it is handed, so it works for any concept atlas that
ships in this shape. To change what the board says, edit the data file, not this code.

The five primitives apply as ethos (design-time board, not the runtime artifact
chain — so no new artifact type, no pack-schema change). There is no model call at
all: the whole board is a deterministic layout of authored data (the strictest form
of the gate sandwich — nothing to sandwich).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from omli.mindmap.icon import icon_for
from omli.mindmap.models import EDGE_RELATIONS, MindMap
from omli.mindmap.self_model import load_doctrine  # reused: generic YAML -> dict loader

# Layout knobs (world units). Rendering caps only — never domain logic.
_COL_W = 300.0          # horizontal gap between topic-area columns
_ROW_H = 118.0          # vertical gap between stacked sub-concepts
_ROOT_Y = -300.0
_AREA_Y = 0.0
_CHILD_Y0 = 170.0       # first sub-concept sits this far below its area node

# Friendly aliases a data author may use, normalized onto the real edge vocabulary
# (omli.mindmap.models.RELATIONS). Unknown relations fall back to "association" via
# MindEdge.from_dict, exactly like any other board.
_RELATION_ALIASES: dict[str, str] = {
    "depends-on": "dependency",
    "depends_on": "dependency",
    "requires": "dependency",
    "elaborates": "elaboration",
    "contradicts": "contradiction",
    "conflicts": "contradiction",
    "background": "context",
}


def load_atlas(path: str | Path) -> dict[str, Any]:
    """Read a concept-atlas file (YAML) into a plain dict. Generic — the path (and
    therefore every concrete name) is supplied by the caller, never here."""
    data = load_doctrine(path)  # same generic loader the self-model board uses
    return data


def _norm_relation(rel: str) -> str:
    r = (rel or "").strip().lower()
    r = _RELATION_ALIASES.get(r, r)
    return r if r in EDGE_RELATIONS else "association"


def build_ds_atlas(atlas: dict[str, Any], *, repo_root: Optional[str | Path] = None) -> dict[str, Any]:
    """Build a concept-atlas board from an authored atlas dict.

    Shape returned: {"ok", "map": <board>, "areas": <int>, "concepts": <int>,
    "edges": <int>}. Every node carries its authored ``detail`` + ``playbook_ref``
    on ``meta`` so a node can open its lesson. When ``repo_root`` is given, each
    ``playbook_ref`` is checked and stamped ``meta.playbook_exists`` (advisory only —
    a missing file never drops the node). Never raises on content: a malformed edge
    is dropped, an orphan concept still renders.
    """
    root = atlas.get("root") or {}
    areas = list(atlas.get("areas") or [])
    concepts = list(atlas.get("concepts") or [])
    raw_edges = list(atlas.get("edges") or [])
    rr = Path(repo_root) if repo_root is not None else None

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    known: set[str] = set()

    def _meta(spec: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
        meta: dict[str, Any] = dict(extra)
        detail = str(spec.get("detail") or "")
        if detail:
            meta["detail"] = detail
        ref = str(spec.get("playbook_ref") or "")
        if ref:
            meta["playbook_ref"] = ref
            section = str(spec.get("playbook_section") or "")
            if section:
                meta["playbook_section"] = section
            if rr is not None:
                meta["playbook_exists"] = (rr / ref).is_file()
        # A judgment-call node may carry a `debate:` ref (a methodology-pack question id) so
        # the node can spawn its convergence-gated debate. Opaque data — core names no method.
        debate = str(spec.get("debate") or "")
        if debate:
            meta["debate"] = debate
        return meta

    # --- root ---------------------------------------------------------------
    root_text = str(root.get("text") or "Atlas")
    root_glyph = str(root.get("glyph") or "goal")
    nodes.append({
        "id": "root", "text": root_text, "kind": "idea", "glyph": root_glyph,
        "x": 0.0, "y": _ROOT_Y, "icon": icon_for(root_text, root_glyph),
        "meta": {"detail": str(root.get("detail") or "")},
    })
    known.add("root")

    # --- topic areas across a centered row ----------------------------------
    n = max(1, len(areas))
    area_x: dict[str, float] = {}
    for i, a in enumerate(areas):
        aid = str(a.get("id") or f"area{i}")
        text = str(a.get("text") or aid)
        glyph = str(a.get("glyph") or "concept")
        x = round((i - (n - 1) / 2) * _COL_W, 1)
        area_x[aid] = x
        nodes.append({
            "id": aid, "text": text, "kind": "idea", "glyph": glyph,
            "x": x, "y": _AREA_Y, "icon": icon_for(text, glyph),
            "meta": _meta(a, {"tier": "area"}),
        })
        known.add(aid)
        edges.append({"id": f"e-root-{aid}", "source": "root", "target": aid,
                      "relation": "elaboration"})

    # --- sub-concepts stacked under their column area -----------------------
    per_col: dict[str, int] = {}
    for c in concepts:
        cid = str(c.get("id") or "")
        if not cid:
            continue
        text = str(c.get("text") or cid)
        glyph = str(c.get("glyph") or "data")
        col = str(c.get("column") or "")
        x = area_x.get(col, 0.0)
        row = per_col.get(col, 0)
        per_col[col] = row + 1
        y = round(_CHILD_Y0 + row * _ROW_H, 1)
        nodes.append({
            "id": cid, "text": text, "kind": "idea", "glyph": glyph,
            "x": x, "y": y, "icon": icon_for(text, glyph),
            "meta": _meta(c, {"tier": "concept", "column": col}),
        })
        known.add(cid)

    # --- authored typed edges (drop anything dangling) ----------------------
    for i, e in enumerate(raw_edges):
        src = str(e.get("source") or "")
        tgt = str(e.get("target") or "")
        if src not in known or tgt not in known:
            continue
        rel = _norm_relation(str(e.get("relation") or "association"))
        edges.append({"id": f"e{i}-{src}-{tgt}", "source": src, "target": tgt,
                      "relation": rel})

    title = str(atlas.get("title") or "Concept Atlas")
    board_id = str(atlas.get("id") or "concept-atlas")
    notes = (f"{title}: {len(areas)} topic areas, {len(concepts)} concepts, "
             f"{len(edges)} typed edges.")
    board: dict[str, Any] = {
        "id": board_id, "name": title, "version": 1, "notes": notes,
        "project": str(atlas.get("project") or ""),
        "nodes": nodes, "edges": edges,
    }
    board = MindMap.from_dict(board).to_dict()
    return {"ok": True, "map": board, "areas": len(areas),
            "concepts": len(concepts), "edges": len(board["edges"])}
