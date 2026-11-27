"""Translate a registered project into mind-map boards (design-time, offline-first).

Given a project (from ``packs/projects.yaml``) this crawls it and emits two boards
the canvas can load directly:

  * a **concept mind map** — the project's real parts (packages, modules, entrypoints,
    docs, data corpora) as nodes, wired by structural relations; and
  * a **RAG ladder** — a runnable retrieval pipeline (source->retriever->agent->output)
    pre-bound to the project's corpus and the registry's default model.

The five primitives apply as ethos (the mind map is design-time only, not part of the
runtime artifact chain — so no new artifact type, no pack-schema change). The gate
sandwich is preserved around the single optional model call:

  pre  : deterministic crawl (``scan_path`` + ``list_components``) BUILDS the whole
         skeleton — a complete, valid board exists before any model is consulted.
  call : one optional ``generate()`` (the "let OMLi decide" seam resolves it to local
         Ollama, escalates to headless Claude, or None -> offline). The model never
         sees the board first and never gets the last word.
  post : schema-validate the model's reply, clamp lengths, map suggested links to
         EXISTING node ids only (dropping anything phantom), dedup themes against the
         board. Anything malformed/absent -> the skeleton stands unchanged.

Pure and injectable (``generate`` is a seam) so the routing + gates are unit-testable
without HTTP or a live model. Names no project in code (Primitive 1): every concrete
project comes from the registry, passed in by the caller.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from omli.ingest.scanner import scan_path
from omli.mindmap.components import list_components
from omli.mindmap.icon import icon_for
from omli.mindmap.interpret import _clamp, _clamp_list, _extract_json_object
from omli.mindmap.models import RELATIONS, MindMap
from omli.mindmap.recommend import _is_duplicate
from omli.mindmap.retrieve import _tokens

Generate = Callable[[str], str]

_REPO = Path(__file__).resolve().parents[2]

# Layout knobs (world units) — deterministic grid, one column per category. These are
# rendering caps, not domain logic; the only project-specific data (names/paths) is read
# from the registry and passed in, never written here (Primitive 1).
_COL_ORDER = ("data", "package", "entrypoint", "module", "docs")
_COL_W = 260.0
_ROW_H = 96.0
_ROOT_Y = -240.0
_MAX_THEMES = 4

# category -> the structural relation from the project root to that kind of part
_ROOT_RELATION = {
    "data": "association",     # a corpus loosely associated with the project
    "package": "elaboration",  # a package expands a part of the project
    "entrypoint": "dependency",  # the project is exercised through its entrypoints
    "module": "elaboration",
    "docs": "context",         # docs give background for the project
}


# --------------------------------------------------------------------------- #
# deterministic skeleton (no model)
# --------------------------------------------------------------------------- #
def _concept_skeleton(project_id: str, path: Path, scan: dict[str, Any],
                      *, root: Path) -> dict[str, Any]:
    """Build the concept board from the real crawl. Always valid, model-free."""
    comp = list_components(str(path), root=root)
    components = comp.get("components", []) if comp.get("ok") else []

    root_node = {
        "id": "root", "text": project_id, "kind": "idea", "glyph": "goal",
        "x": 0.0, "y": _ROOT_Y, "icon": icon_for(project_id, "goal"),
        "meta": {"project": project_id, "path": str(path),
                 "marker": scan.get("marker"), "languages": scan.get("languages", [])},
    }
    nodes: list[dict[str, Any]] = [root_node]
    edges: list[dict[str, Any]] = []

    # one node per crawled component, grouped into columns by category
    col_counts: dict[str, int] = {}
    # (node_id, rel) for later package<-module nesting
    by_id: dict[str, dict[str, Any]] = {}
    for i, c in enumerate(components):
        category = c.get("category", "module")
        col = _COL_ORDER.index(category) if category in _COL_ORDER else len(_COL_ORDER)
        row = col_counts.get(category, 0)
        col_counts[category] = row + 1
        nid = f"c{i}"
        node = {
            "id": nid, "text": c.get("name", nid), "kind": "component",
            "glyph": c.get("glyph", "concept"), "icon": c.get("icon", {}),
            "x": round((col - len(_COL_ORDER) / 2) * _COL_W, 1),
            "y": round(row * _ROW_H, 1),
            "meta": {
                "project": project_id,
                "path": c.get("path", ""),
                "rel": c.get("rel", ""),
                "kind": category,
                "description": c.get("description", ""),
            },
        }
        nodes.append(node)
        by_id[nid] = {"rel": c.get("rel", ""), "category": category}

    # edges: nest modules under the package whose rel is their path prefix; otherwise
    # link the part straight to the root with its category's structural relation.
    packages = [(nid, meta["rel"]) for nid, meta in by_id.items()
                if meta["category"] == "package" and meta["rel"]]
    ek = 0
    for nid, meta in by_id.items():
        rel, category = meta["rel"], meta["category"]
        parent = None
        if category == "module" and rel:
            # longest matching package rel wins
            cand = [(pid, prel) for pid, prel in packages
                    if rel.replace("\\", "/").startswith(prel.replace("\\", "/") + "/")]
            if cand:
                parent = max(cand, key=lambda pr: len(pr[1]))[0]
        if parent is not None:
            edges.append({"id": f"e{ek}", "source": nid, "target": parent,
                          "relation": "dependency"})
        else:
            edges.append({"id": f"e{ek}", "source": "root", "target": nid,
                          "relation": _ROOT_RELATION.get(category, "elaboration")})
        ek += 1

    n = len(components)
    langs = ", ".join(scan.get("languages", []) or []) or "mixed"
    notes = f"Auto-generated map of {project_id}: {n} components ({langs})."
    return {"id": f"{project_id}-map", "name": f"{project_id} — map", "version": 1,
            "notes": notes, "project": project_id, "nodes": nodes, "edges": edges}


def _rag_skeleton(project_id: str, path: Path, scan: dict[str, Any]) -> dict[str, Any]:
    """A runnable RAG ladder bound to the project corpus + the registry's default model.

    Reuses the mind-map's own ladder builder so the pipeline shape (and its validity)
    stays defined in exactly one place."""
    from omli.mindmap.autodesign import _ladder_board

    readme = (scan.get("readme") or "").strip().splitlines()
    seed = (readme[0].lstrip("# ").strip() if readme else "") or f"Answer questions about {project_id}"
    board, _src = _ladder_board(seed, [], {"name": project_id, "path": str(path)}, None)
    board["id"] = f"{project_id}-rag"
    board["name"] = f"{project_id} — RAG flow"
    board["project"] = project_id
    board["notes"] = f"Auto-generated RAG ladder over the {project_id} corpus."
    return board


# --------------------------------------------------------------------------- #
# post-gate: fold a validated model reply into the concept board
# --------------------------------------------------------------------------- #
def _enrich(board: dict[str, Any], completion: str) -> bool:
    """Merge model output into `board` in place. Returns True if anything was used.

    Deterministic and defensive: a suggested summary is clamped; fresh themes become
    generated nodes (deduped against the board); links are accepted ONLY between nodes
    that already exist and only with a known relation. Nothing here can invent a node id
    or point an edge at a phantom target."""
    obj = _extract_json_object(completion)
    if not obj:
        return False
    used = False

    summary = _clamp(obj.get("summary", ""), 240)
    if summary:
        board["notes"] = f"{summary} {board['notes']}".strip()
        used = True

    seen: list[set[str]] = [set(_tokens(n["text"])) for n in board["nodes"]]
    themes = _clamp_list(obj.get("themes"), max_items=_MAX_THEMES, item_limit=40)
    tk = 0
    for theme in themes:
        if _is_duplicate(theme, seen):
            continue
        seen.append(set(_tokens(theme)))
        nid = f"t{tk}"
        tk += 1
        board["nodes"].append({
            "id": nid, "text": theme, "kind": "generated", "glyph": "concept",
            "x": round((-len(_COL_ORDER) / 2 - 1) * _COL_W, 1),
            "y": round(_ROOT_Y + tk * _ROW_H, 1), "icon": icon_for(theme, "concept"),
            "meta": {"source": "model-theme"},
        })
        board["edges"].append({"id": f"et{nid}", "source": "root", "target": nid,
                               "relation": "association"})
        used = True

    # links between EXISTING nodes only, matched by node text (case-insensitive)
    text_to_id = {n["text"].strip().lower(): n["id"] for n in board["nodes"]}
    have = {(e["source"], e["target"]) for e in board["edges"]}
    links = obj.get("links")
    lk = 0
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, dict):
                continue
            src = text_to_id.get(str(link.get("from", "")).strip().lower())
            dst = text_to_id.get(str(link.get("to", "")).strip().lower())
            if not src or not dst or src == dst or (src, dst) in have:
                continue
            rel = str(link.get("relation", "association"))
            if rel not in RELATIONS:
                rel = "association"
            board["edges"].append({"id": f"el{lk}", "source": src, "target": dst,
                                   "relation": rel})
            have.add((src, dst))
            lk += 1
            used = True
    return used


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def build_project_map(project_id: str, path: str | Path, *,
                      generate: Optional[Generate] = None,
                      include_rag: bool = True,
                      root: Optional[Path] = None) -> dict[str, Any]:
    """Translate one project into a concept map (+ optional RAG ladder).

    Shape: {"ok", "project", "map": <board>, "rag": <board>|None, "source":
    "model"|"offline"}. Never raises — a missing project yields ``ok=False`` with an
    empty concept board so a caller/UI degrades cleanly.
    """
    root = root or _REPO
    path = Path(path)
    scan = scan_path(path)
    if not scan.get("exists"):
        empty = {"id": f"{project_id}-map", "name": f"{project_id} — map", "version": 1,
                 "notes": f"{project_id} not found on disk.", "project": project_id,
                 "nodes": [], "edges": []}
        return {"ok": False, "error": f"path does not exist: {path}",
                "project": project_id, "map": empty, "rag": None, "source": "offline"}

    board = _concept_skeleton(project_id, path, scan, root=root)

    source = "offline"
    if generate is not None:
        try:
            langs = ", ".join(scan.get("languages", []) or []) or "mixed"
            names = ", ".join(n["text"] for n in board["nodes"] if n["kind"] == "component")
            prompt = (
                "You are mapping a software project onto a concept mind map. Below are the "
                "project's real components. Interpret it and reply with ONLY a JSON object:\n"
                '  "summary" - one sentence on what the project is (max 30 words)\n'
                '  "themes"  - up to 4 short cross-cutting theme phrases NOT already a component\n'
                '  "links"   - up to 6 structural links between EXISTING components, each an '
                'object {"from": <component name>, "to": <component name>, "relation": '
                f'<one of: {", ".join(RELATIONS)}>}}\n\n'
                f"PROJECT: {project_id} ({langs})\n"
                f"README: {_clamp(scan.get('readme', ''), 500)}\n"
                f"COMPONENTS: {names}\n\nJSON:"
            )
            completion = generate(prompt)
            if _enrich(board, completion):
                source = "model"
        except Exception:
            source = "offline"  # skeleton already stands; never let a model crash it

    # Normalize to the canonical board shape (icons backfilled, edge labels present,
    # kinds/relations validated) so what the library stores round-trips unchanged.
    board = MindMap.from_dict(board).to_dict()
    rag = None
    if include_rag:
        rag = MindMap.from_dict(_rag_skeleton(project_id, path, scan)).to_dict()
    return {"ok": True, "project": project_id, "map": board, "rag": rag, "source": source}


def build_all(*, root: Optional[Path] = None, include_rag: bool = True,
              ai: bool = False, save: bool = True) -> list[dict[str, Any]]:
    """Crawl every registered project into the board library. Returns a per-project summary.

    ``ai`` opts into the "let OMLi decide" model pass (local Ollama, escalating to headless
    Claude for open-ended projects, offline otherwise); default is deterministic-only.
    """
    from omli.roadmap.collect import registered_projects

    root = root or _REPO
    out: list[dict[str, Any]] = []
    for proj in registered_projects():
        pid, ppath = proj["id"], proj["path"]
        generate = decide_generate(pid, ppath, scan_hint=None) if ai else None
        res = build_project_map(pid, ppath, generate=generate, include_rag=include_rag,
                                root=root)
        saved: list[str] = []
        if save and res.get("ok"):
            from omli.mindmap.store import save_map
            saved.append(save_map(res["map"]))
            if res.get("rag"):
                saved.append(save_map(res["rag"]))
        out.append({"project": pid, "ok": res.get("ok", False),
                    "source": res.get("source"), "saved": saved})
    return out


def decide_generate(project_id: str, path: str, *, scan_hint: Optional[dict] = None
                    ) -> Optional[Generate]:
    """The "let OMLi decide" seam: pick + wire a model for this project, or None (offline).

    Delegates the choice to the governed intake model-selector (``omli.genesis.model``):
    local Ollama by default, escalate to headless Claude (subscription login only) when the
    project reads as open-ended, and None when neither is reachable so callers fall back to
    the deterministic skeleton.
    """
    try:
        from omli.genesis.model import choose_model, get_generate
        scan = scan_hint or scan_path(Path(path))
        goal = (scan.get("readme", "") or project_id)[:400]
        base = {"goal": goal, "type": "", "constraints": ""}
        return get_generate(choose_model(base))
    except Exception:
        return None
