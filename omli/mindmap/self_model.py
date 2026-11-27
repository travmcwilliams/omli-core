"""Render a project's *doctrine* as a mind-map board (design-time, offline-first).

Companion to ``omli.mindmap.project_map``. Where ``project_map`` crawls a project
into a structural file-tree board ("how it is built"), this arranges an authored
**doctrine spine** — the platform's own operating model — and then hangs the real
crawled modules under whichever spine node they embody ("how it works").

The doctrine is pure DATA (see ``context/omli.self-model.yaml``): a root, a set of
spine nodes each carrying ``modules:`` path-prefixes, plus optional ``chain`` and
``gates`` flow lanes. This module NAMES NONE OF IT (Primitive 1) — it only lays
out whatever doctrine dict it is handed, so it works for any project that ships a
self-model file. To change what the board says, edit the data file, not this code.

The five primitives apply as ethos (design-time board, not the runtime artifact
chain — so no new artifact type, no pack-schema change). The gate sandwich is
preserved around the single optional model call, exactly as in ``project_map``:

  pre  : the deterministic crawl (``list_components``) + doctrine layout BUILD the
         whole board — a complete, valid board exists before any model is consulted.
  call : one optional ``generate()`` (the "let OMLi decide" seam). The model never
         sees the board first and never gets the last word.
  post : ``project_map._enrich`` folds only a length-clamped summary, deduped
         themes, and links between EXISTING nodes; anything malformed is dropped.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from omli.mindmap.components import _py_docstring, _read
from omli.mindmap.icon import icon_for
from omli.mindmap.models import EDGE_RELATIONS, FLOW, MindMap
from omli.mindmap.project_map import _enrich

Generate = Callable[[str], str]

_REPO = Path(__file__).resolve().parents[2]

# Layout knobs (world units). Rendering caps only — never domain logic.
_COL_W = 340.0          # horizontal gap between spine nodes
_ROW_H = 104.0          # vertical gap between a node's stacked children
_ROOT_Y = -360.0
_SPINE_Y = 0.0
_CHAIN_Y = -640.0       # the artifact-chain flow lane, above the root
_GATE_Y = -180.0        # the gate-sandwich flow lane
_CHILD_Y0 = 150.0       # first attached module sits this far below its spine node
_MAX_ATTACH = 6         # cap modules shown per spine node (keep the board readable)
_STEP_W = 210.0         # horizontal gap between flow-lane steps


def load_doctrine(path: str | Path) -> dict[str, Any]:
    """Read a self-model doctrine file (YAML) into a plain dict. Generic — the path
    (and therefore every concrete name) is supplied by the caller, never here."""
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("doctrine must be a mapping")
    return data


def _norm(rel: str) -> str:
    return (rel or "").replace("\\", "/").strip("/").lower()


def _best_spine(rel: str, spine_prefixes: list[tuple[str, list[str]]]) -> Optional[str]:
    """Return the spine key whose longest ``modules`` prefix matches ``rel`` (or None).

    A prefix matches when it is a path-segment prefix of ``rel`` (``omli/gates`` vs
    ``omli/gates/pre.py``) OR names the file exactly by stem (``omli/agents/reflector``
    vs ``omli/agents/reflector.py``) — so a specific file wins over its parent package.
    """
    r = _norm(rel)
    if not r:
        return None
    rstem = r[:-3] if r.endswith(".py") else r
    best_key, best_len = None, -1
    for key, prefixes in spine_prefixes:
        for pfx in prefixes:
            p = _norm(pfx)
            if p and (r == p or r.startswith(p + "/") or rstem == p) and len(p) > best_len:
                best_key, best_len = key, len(p)
    return best_key


def _scan_prefix(path: Path, prefix: str) -> list[Path]:
    """Real .py files a doctrine prefix points at: the immediate members of a package
    directory, and/or the single ``<prefix>.py`` module. Deterministic (sorted)."""
    out: list[Path] = []
    base = path / Path(prefix)
    if base.is_dir():
        out.extend(sorted(base.glob("*.py")))
    pyfile = path / Path(prefix + ".py")
    if pyfile.is_file():
        out.append(pyfile)
    return out


def _flow_lane(steps: list[str], *, prefix: str, glyph: str, x0: float, y: float,
               nodes: list[dict], edges: list[dict]) -> Optional[str]:
    """Lay a list of step labels as a left-to-right ``flow`` lane. Returns the id of
    the first node (the lane head) so the caller can anchor it to a spine node."""
    head: Optional[str] = None
    prev: Optional[str] = None
    for i, label in enumerate(steps):
        nid = f"{prefix}{i}"
        nodes.append({
            "id": nid, "text": str(label), "kind": "idea", "glyph": glyph,
            "x": round(x0 + i * _STEP_W, 1), "y": round(y, 1),
            "icon": icon_for(str(label), glyph), "meta": {"lane": prefix},
        })
        if head is None:
            head = nid
        if prev is not None:
            edges.append({"id": f"e-{prefix}{i}", "source": prev, "target": nid,
                          "relation": FLOW})
        prev = nid
    return head


def build_self_model(doctrine: dict[str, Any], project_id: str, path: str | Path, *,
                     generate: Optional[Generate] = None) -> dict[str, Any]:
    """Build a "how it works" board from a doctrine dict + the project's real modules.

    ``path`` is the project root the doctrine's ``modules:`` prefixes are resolved
    against. Shape: {"ok", "project", "map": <board>, "source": "model"|"offline",
    "attached": <int>, "unmatched": <int>}. Never raises — a bad scan still yields the
    doctrine skeleton so a caller/UI degrades cleanly.
    """
    spine = doctrine.get("primitives") or doctrine.get("spine") or []
    droot = doctrine.get("root") or {}

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    # --- root ---------------------------------------------------------------
    root_text = str(droot.get("text") or project_id)
    root_glyph = str(droot.get("glyph") or "goal")
    nodes.append({
        "id": "root", "text": root_text, "kind": "idea", "glyph": root_glyph,
        "x": 0.0, "y": _ROOT_Y, "icon": icon_for(root_text, root_glyph),
        "meta": {"project": project_id, "detail": str(droot.get("detail") or "")},
    })

    # --- spine (one node per primitive) -------------------------------------
    n = max(1, len(spine))
    spine_x: dict[str, float] = {}
    spine_prefixes: list[tuple[str, list[str]]] = []
    for i, s in enumerate(spine):
        key = str(s.get("key") or f"s{i}")
        text = str(s.get("text") or key)
        glyph = str(s.get("glyph") or "concept")
        x = round((i - (n - 1) / 2) * _COL_W, 1)
        spine_x[key] = x
        nodes.append({
            "id": key, "text": text, "kind": "idea", "glyph": glyph,
            "x": x, "y": _SPINE_Y, "icon": icon_for(text, glyph),
            "meta": {"detail": str(s.get("detail") or ""), "primitive": key},
        })
        edges.append({"id": f"e-root-{key}", "source": "root", "target": key,
                      "relation": "elaboration"})
        prefixes = [str(p) for p in (s.get("modules") or [])]
        if prefixes:
            spine_prefixes.append((key, prefixes))

    # --- flow lanes: artifact chain + gate sandwich -------------------------
    for lane_key, prefix in (("chain", "ch"), ("gates", "gt")):
        lane = doctrine.get(lane_key) or {}
        steps = [str(x) for x in (lane.get("steps") or [])]
        if not steps:
            continue
        y = _CHAIN_Y if lane_key == "chain" else _GATE_Y
        x0 = round(-(len(steps) - 1) / 2 * _STEP_W, 1)
        head = _flow_lane(steps, prefix=prefix, glyph=str(lane.get("glyph") or "milestone"),
                          x0=x0, y=y, nodes=nodes, edges=edges)
        anchor = str(lane.get("anchor") or "")
        rel = str(lane.get("relation") or "context")
        if rel not in EDGE_RELATIONS:
            rel = "context"
        if head and anchor in spine_x:
            edges.append({"id": f"e-anchor-{prefix}", "source": anchor, "target": head,
                          "relation": rel})

    # --- attach real modules under the spine node they embody ---------------
    # Scan each primitive's declared prefixes directly (not the global palette, whose
    # repo-wide caps would starve most primitives), dedupe by path, then assign every
    # file to the longest-matching prefix so a specific file wins over its package.
    ppath = Path(path)
    discovered: dict[str, Path] = {}   # rel -> abs path (dedup)
    for _key, prefixes in spine_prefixes:
        for pfx in prefixes:
            for f in _scan_prefix(ppath, pfx):
                try:
                    rel = str(f.relative_to(ppath))
                except ValueError:
                    continue
                discovered.setdefault(rel, f)

    attached = 0
    unmatched = 0
    per_spine: dict[str, list[tuple[str, Path]]] = {}
    for rel, f in sorted(discovered.items()):
        key = _best_spine(rel, spine_prefixes)
        if key is not None:
            per_spine.setdefault(key, []).append((rel, f))

    for key, items in per_spine.items():
        for row, (rel, f) in enumerate(items):
            if row >= _MAX_ATTACH:
                unmatched += len(items) - _MAX_ATTACH
                break
            # a package's __init__.py stands in for the package itself
            is_pkg = f.name == "__init__.py"
            name = f.parent.name if is_pkg else f.stem
            glyph = "system" if is_pkg else "concept"
            desc = _py_docstring(_read(f))
            nid = f"m{attached}"
            attached += 1
            nodes.append({
                "id": nid, "text": name, "kind": "component", "glyph": glyph,
                "icon": icon_for(name, glyph),
                "x": round(spine_x[key], 1),
                "y": round(_CHILD_Y0 + row * _ROW_H, 1),
                "meta": {
                    "project": project_id, "path": str(f),
                    "rel": rel, "kind": "package" if is_pkg else "module",
                    "description": desc or f"Source module `{rel}`.", "embodies": key,
                },
            })
            edges.append({"id": f"e-{key}-{nid}", "source": key, "target": nid,
                          "relation": "elaboration"})

    title = str(doctrine.get("title") or f"How {project_id} works")
    board_id = str(doctrine.get("id") or f"{project_id}-how-it-works")
    notes = (f"{title}: {len(spine)} primitives, {attached} real modules attached"
             + (f", {unmatched} more not shown." if unmatched else "."))
    board: dict[str, Any] = {
        "id": board_id, "name": title, "version": 1, "notes": notes,
        "project": project_id, "nodes": nodes, "edges": edges,
    }

    # --- optional post-gated model enrichment (never the last word) ---------
    source = "offline"
    if generate is not None:
        try:
            labels = ", ".join(s.get("text", "") for s in spine)
            prompt = (
                "You are annotating a concept map of how a software platform works. "
                "Its pillars are listed below. Reply with ONLY a JSON object:\n"
                '  "summary" - one sentence on what the platform is (max 30 words)\n'
                '  "themes"  - up to 4 short cross-cutting themes NOT already a pillar\n'
                '  "links"   - up to 6 links between EXISTING pillars, each {"from",'
                ' "to", "relation"}\n\n'
                f"PLATFORM: {project_id}\nPILLARS: {labels}\n\nJSON:"
            )
            if _enrich(board, generate(prompt)):
                source = "model"
        except Exception:
            source = "offline"  # the skeleton already stands; never let a model crash it

    board = MindMap.from_dict(board).to_dict()
    return {"ok": True, "project": project_id, "map": board, "source": source,
            "attached": attached, "unmatched": unmatched}
