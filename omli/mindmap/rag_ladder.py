"""RAG pipeline ladder — validate, export, and (dry-)run a visual RAG pipeline.

The mind-map canvas can hold, besides free-form ideas, a *ladder* of typed rung
nodes (source / context-group / retriever / reranker / agent / prompt / output)
wired by directional ``flow`` edges. Each rung binds to REAL OMLi catalog data
via ``MindNode.meta``:

    source.meta.catalog_ref = {"name": "<project>", "path": "C:/.../<project-dir>"}
    agent.meta.catalog_ref  = {"model_id": "<model>", "serving_tag": "<tag>", ...}
    retriever.meta.params   = {"k": 5, "query": "..."}

This module is pure + injectable, mirroring the seams already proven in
``recommend.py`` / ``expand.py``:

  * ``build_catalog`` reuses the existing project + model registry loaders (data,
    not code — Primitive 1) so the UI dropdowns are populated from real config.
  * ``validate_ladder`` is a pure graph check (acyclic flow, bound sources, a
    reachable bound agent, a terminal output) returning a topological order.
  * ``ladder_spec_section`` renders the ladder into the Claude handoff spec.
  * ``execute_ladder`` topologically runs the ladder over real project corpora
    (``retrieve(root=...)``) and one Ollama call per agent rung, degrading to a
    deterministic offline path exactly like ``recommend`` so it never stalls.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from omli.mindmap.models import FLOW, RUNG_KINDS, MindMap, MindNode
from omli.mindmap.retrieve import _tokens, retrieve

_REPO = Path(__file__).resolve().parents[2]
# The model registry the agent dropdown reads from. Data-selectable (a filename,
# not a hard-coded model) — swap for another packs/model_registry.*.yaml to
# offer a different agent catalog.
_MODEL_REGISTRY_FILE = "model_registry.omli_os.yaml"

# A `generate` maps a prompt string to a completion string (OllamaModel.generate
# satisfies it; tests inject a stub) — same contract as expand.Generate.
Generate = Callable[[str], str]
# A retrieval function: (query, k, root) -> [{source,title,snippet,score}].
RetrieveFn = Callable[..., list[dict[str, Any]]]


# --- catalog: real sources (projects) + agents (models) ---------------------

def build_catalog(*, projects_registry: Any = None,
                  model_registry: Any = None) -> dict[str, Any]:
    """Assemble the rung-binding catalog from already-loaded registries.

    Pure + defensive: unreadable/absent registries simply contribute an empty
    list rather than raising, so the canvas dropdowns never hard-fail.
    """
    sources: list[dict[str, Any]] = []
    if projects_registry is not None:
        for e in getattr(projects_registry, "entries", ()):  # ProjectEntry
            sources.append({
                "id": e.name,
                "name": e.name,
                "path": e.path,
                "active": not getattr(e, "skip", False),
            })

    agents: list[dict[str, Any]] = []
    if model_registry is not None:
        for m in getattr(model_registry, "models", ()):  # ModelEntry
            agents.append({
                "id": m.model_id,
                "name": m.display_name,
                "serving_tag": getattr(m, "serving_tag", None) or m.model_id,
                "endpoint": m.endpoint,
                "provider": m.provider_kind,
                "adapter": m.adapter,
                "status": m.status,
            })
    return {"sources": sources, "agents": agents}


def list_catalog(root: Path | None = None) -> dict[str, Any]:
    """Load the project + model registries from disk and build the catalog.

    Each load is isolated: a missing or malformed registry yields an empty list
    for that half of the catalog instead of failing the whole request.
    """
    root = root or _REPO
    projects_registry = None
    model_registry = None
    try:
        from omli.ingest.registry import load_project_registry
        projects_registry = load_project_registry(root / "packs" / "projects.yaml")
    except Exception:
        projects_registry = None
    try:
        from omli.models.registry import load_registry
        model_registry = load_registry(root / "packs" / _MODEL_REGISTRY_FILE)
    except Exception:
        model_registry = None
    return build_catalog(projects_registry=projects_registry,
                         model_registry=model_registry)


# --- flow-graph helpers (pure) ----------------------------------------------

def _rungs(graph: MindMap) -> list[MindNode]:
    return [n for n in graph.nodes if n.kind in RUNG_KINDS]


def _flow_graph(graph: MindMap) -> tuple[set[str], dict[str, list[str]], dict[str, list[str]]]:
    """Return (rung ids, successors, predecessors) over ``flow`` edges only.

    Only edges whose BOTH endpoints are rung nodes count, so a stray flow edge to
    an idea node cannot corrupt the pipeline topology.
    """
    ids = {n.id for n in _rungs(graph)}
    succ: dict[str, list[str]] = {i: [] for i in ids}
    pred: dict[str, list[str]] = {i: [] for i in ids}
    for e in graph.edges:
        if e.relation != FLOW:
            continue
        if e.source in ids and e.target in ids:
            succ[e.source].append(e.target)
            pred[e.target].append(e.source)
    return ids, succ, pred


def _toposort(ids: set[str], succ: dict[str, list[str]],
              pred: dict[str, list[str]], order_hint: list[str]) -> Optional[list[str]]:
    """Kahn topological sort; returns None if the flow graph has a cycle.

    ``order_hint`` (board node order) breaks ties deterministically, matching the
    stable-ordering convention used elsewhere in the mind-map module.
    """
    indeg = {i: len(pred[i]) for i in ids}
    rank = {nid: k for k, nid in enumerate(order_hint)}
    ready = sorted((i for i in ids if indeg[i] == 0), key=lambda i: rank.get(i, 1 << 30))
    out: list[str] = []
    while ready:
        node = ready.pop(0)
        out.append(node)
        for nxt in succ[node]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                # insert keeping deterministic order
                ready.append(nxt)
                ready.sort(key=lambda i: rank.get(i, 1 << 30))
    return out if len(out) == len(ids) else None


def _reachable(starts: set[str], succ: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(starts)
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(succ.get(cur, ()))
    return seen


def _source_bound(n: MindNode) -> bool:
    ref = n.meta.get("catalog_ref")
    return isinstance(ref, dict) and bool(ref.get("path"))


def _agent_bound(n: MindNode) -> bool:
    ref = n.meta.get("catalog_ref")
    return isinstance(ref, dict) and bool(ref.get("model_id"))


def _label(n: MindNode) -> str:
    ref = n.meta.get("catalog_ref")
    if isinstance(ref, dict):
        return str(ref.get("name") or ref.get("model_id") or n.text or n.kind)
    return n.text or n.kind


# --- validation --------------------------------------------------------------

def validate_ladder(graph: MindMap) -> dict[str, Any]:
    """Validate the RAG ladder embedded in a board.

    Shape: {"ok": bool, "errors": [str], "warnings": [str], "order": [node_id]}.
    Checks: flow is acyclic; ≥1 bound source; ≥1 bound agent reachable from a
    source; ≥1 output with no outgoing flow, reachable from an agent.
    """
    rungs = _rungs(graph)
    errors: list[str] = []
    warnings: list[str] = []
    if not rungs:
        return {"ok": False, "errors": ["no RAG rung nodes on the board"],
                "warnings": [], "order": []}

    ids, succ, pred = _flow_graph(graph)
    order_hint = [n.id for n in graph.nodes]
    order = _toposort(ids, succ, pred, order_hint)
    if order is None:
        errors.append("flow has a cycle")
        order = [n.id for n in rungs]

    by_id = {n.id: n for n in rungs}
    sources = [n for n in rungs if n.kind == "source"]
    agents = [n for n in rungs if n.kind == "agent"]
    outputs = [n for n in rungs if n.kind == "output"]

    if not sources:
        errors.append("pipeline has no source rung")
    for n in sources:
        if not _source_bound(n):
            errors.append(f"source '{_label(n)}' is not bound to a project")

    if not agents:
        errors.append("pipeline has no agent rung")
    for n in agents:
        if not _agent_bound(n):
            errors.append(f"agent '{_label(n)}' is not bound to a model")

    if not outputs:
        errors.append("pipeline does not terminate in an output rung")

    # reachability (only meaningful when the flow is acyclic)
    if order is not None and not any(e.startswith("flow has a cycle") for e in errors):
        from_sources = _reachable({n.id for n in sources}, succ)
        unreachable_agents = [n for n in agents if n.id not in from_sources]
        if agents and unreachable_agents and sources:
            for n in unreachable_agents:
                warnings.append(f"agent '{_label(n)}' is not reachable from a source")
        from_agents = _reachable({n.id for n in agents}, succ)
        terminal_outputs = [n for n in outputs if not succ.get(n.id)]
        if outputs and not any(n.id in from_agents for n in terminal_outputs):
            warnings.append("no output rung is reachable from an agent")

    # retriever/context-group hints (non-fatal)
    for n in rungs:
        if n.kind == "retriever":
            k = (n.meta.get("params") or {}).get("k")
            if k is not None and (not isinstance(k, int) or k <= 0):
                warnings.append(f"retriever '{_label(n)}' has an invalid k")

    return {"ok": not errors, "errors": errors, "warnings": warnings, "order": order}


# --- spec export -------------------------------------------------------------

def ladder_spec_section(graph: MindMap) -> str:
    """Render the RAG ladder as a Markdown section for the Claude handoff spec.

    Returns "" when the board contains no rung nodes, so idea-only boards export
    exactly as before.
    """
    rungs = _rungs(graph)
    if not rungs:
        return ""
    result = validate_ladder(graph)
    order = result["order"] or [n.id for n in rungs]
    by_id = {n.id: n for n in rungs}
    _, succ, _ = _flow_graph(graph)

    lines: list[str] = [f"## RAG pipeline ({len(rungs)} rungs)"]
    for i, nid in enumerate(order, 1):
        n = by_id.get(nid)
        if not n:
            continue
        bind = ""
        ref = n.meta.get("catalog_ref")
        if isinstance(ref, dict):
            if ref.get("path"):
                bind = f" → project `{ref.get('name')}` ({ref.get('path')})"
            elif ref.get("model_id"):
                bind = f" → model `{ref.get('serving_tag') or ref.get('model_id')}`"
        params = n.meta.get("params") or {}
        pstr = ""
        if params:
            pstr = " · " + ", ".join(f"{k}={v}" for k, v in params.items()
                                     if v not in (None, ""))
        downstream = [_label(by_id[t]) for t in succ.get(nid, []) if t in by_id]
        arrow = f"  ⇒ {', '.join(downstream)}" if downstream else ""
        lines.append(f"{i}. [{n.kind}] {_label(n)}{bind}{pstr}{arrow}")

    if not result["ok"]:
        lines.append("")
        lines.append("> NOTE: this ladder is not yet valid — "
                     + "; ".join(result["errors"]))
    return "\n".join(lines)


# --- execution (dry-run) -----------------------------------------------------

def _default_generate() -> Generate:
    from omli.mindmap.expand import _default_generate as _g
    return _g()


def _rerank(snippets: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Deterministic re-score: primary by retrieval score, tie-break by lexical
    overlap of the snippet title/snippet with the query. No model call."""
    q = set(_tokens(query))

    def overlap(s: dict[str, Any]) -> int:
        toks = set(_tokens(str(s.get("title", "")) + " " + str(s.get("snippet", ""))))
        return len(q & toks)

    return sorted(snippets, key=lambda s: (float(s.get("score", 0.0)), overlap(s)),
                  reverse=True)


def _offline_answer(query: str, snippets: list[dict[str, Any]],
                    prompt_text: str) -> str:
    """Deterministic, model-free agent output so the ladder never stalls."""
    head = prompt_text.strip() or f"Answer for: {query}".strip()
    if not snippets:
        return f"{head}\n\n(no grounding retrieved)"
    bullets = "\n".join(
        f"- [{s.get('title', 'source')}] {str(s.get('snippet', ''))[:160]}"
        for s in snippets[:5]
    )
    return f"{head}\n\nGrounded in:\n{bullets}"


def _build_agent_prompt(query: str, snippets: list[dict[str, Any]],
                        prompt_text: str) -> str:
    context = "\n".join(
        f"- [{s.get('title', 'source')}] {s.get('snippet', '')}" for s in snippets
    ) or "- (no grounding retrieved)"
    instruction = prompt_text.strip() or (
        "Answer the user's query using ONLY the retrieved context. Be concise and "
        "cite the sources you used by their [title]."
    )
    return (
        "You are the agent rung of a RAG pipeline inside OMLi, a local-first AI "
        "platform.\n\n"
        f"USER QUERY:\n{query}\n\n"
        f"RETRIEVED CONTEXT:\n{context}\n\n"
        f"INSTRUCTION:\n{instruction}\n\nANSWER:"
    )


def execute_ladder(
    graph: MindMap,
    query: str,
    *,
    generate: Optional[Generate] = None,
    retrieve_fn: Optional[RetrieveFn] = None,
) -> dict[str, Any]:
    """Topologically run the ladder and return the artifact + per-rung trace.

    Injectable seams (mirroring recommend.py): ``generate`` for the agent rung's
    model call, ``retrieve_fn`` for retrieval. Both default lazily to the real
    implementations. Any model failure falls back to a deterministic answer, so
    the run always completes; the top-level ``source`` reports which path ran.
    """
    query = (query or "").strip()
    result = validate_ladder(graph)
    if not result["ok"]:
        return {"ok": False, "source": "offline", "order": result["order"],
                "errors": result["errors"], "rungs": [], "artifact": "",
                "retrieved": []}

    retrieve_fn = retrieve_fn or retrieve
    gen = generate or _default_generate()

    order: list[str] = result["order"]
    by_id = {n.id: n for n in _rungs(graph)}
    _, _, pred = _flow_graph(graph)

    outputs: dict[str, dict[str, Any]] = {}
    trace: list[dict[str, Any]] = []
    run_source = "ollama"
    agent_ran = False
    reached_agent_snippets: list[dict[str, Any]] = []

    def _upstream(nid: str) -> list[dict[str, Any]]:
        return [outputs[p] for p in pred.get(nid, []) if p in outputs]

    def _roots(ups: list[dict[str, Any]]) -> list[dict[str, str]]:
        roots: list[dict[str, str]] = []
        for u in ups:
            if u.get("type") == "corpus" and u.get("root"):
                roots.append({"name": u.get("name", ""), "root": u["root"]})
            elif u.get("type") == "roots":
                roots.extend(u.get("roots", []))
        return roots

    def _snips(ups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for u in ups:
            if u.get("type") == "snippets":
                out.extend(u.get("snippets", []))
        return out

    def _prompts(ups: list[dict[str, Any]]) -> str:
        parts = [u.get("text", "") for u in ups if u.get("type") == "prompt"]
        return "\n".join(p for p in parts if p).strip()

    for nid in order:
        n = by_id.get(nid)
        if not n:
            continue
        ups = _upstream(nid)
        status = "ok"
        note = ""
        out: dict[str, Any] = {}

        if n.kind == "source":
            ref = n.meta.get("catalog_ref") or {}
            path = ref.get("path")
            if path:
                out = {"type": "corpus", "root": path, "name": ref.get("name", "")}
            else:
                status, note = "skipped", "source is not bound to a project"

        elif n.kind == "context-group":
            roots = _roots(ups)
            out = {"type": "roots", "roots": roots}
            if not roots:
                status, note = "skipped", "no upstream source"

        elif n.kind == "retriever":
            roots = _roots(ups)
            params = n.meta.get("params") or {}
            k = params.get("k")
            k = int(k) if isinstance(k, (int, float)) and int(k) > 0 else 5
            q = str(params.get("query") or query)
            merged: list[dict[str, Any]] = []
            if not roots:
                status, note = "skipped", "no upstream source/corpus"
            for r in roots:
                try:
                    merged.extend(retrieve_fn(q, k=k, root=Path(r["root"])))
                except Exception as exc:  # a bad path must not crash the ladder
                    note = f"retrieval error on {r.get('name') or r.get('root')}: {exc}"
            merged = _rerank(merged, q)[:k]
            out = {"type": "snippets", "snippets": merged, "k": k, "query": q}

        elif n.kind == "reranker":
            snips = _rerank(_snips(ups), query)
            out = {"type": "snippets", "snippets": snips}
            if not snips:
                status, note = "skipped", "no upstream snippets"

        elif n.kind == "prompt":
            template = str((n.meta.get("params") or {}).get("template") or n.text or "")
            out = {"type": "prompt", "text": template}

        elif n.kind == "agent":
            snips = _snips(ups)
            prompt_text = _prompts(ups)
            reached_agent_snippets = snips
            ref = n.meta.get("catalog_ref") or {}
            model = ref.get("serving_tag") or ref.get("model_id") or "(unbound)"
            agent_ran = True
            text = ""
            src = "ollama"
            try:
                text = (gen(_build_agent_prompt(query, snips, prompt_text)) or "").strip()
                if not text:
                    raise ValueError("empty completion")
            except Exception:
                text = _offline_answer(query, snips, prompt_text)
                src = "offline"
                run_source = "offline"
            out = {"type": "completion", "model": model, "source": src, "text": text}

        elif n.kind == "output":
            text = ""
            for u in ups:
                if u.get("type") == "completion":
                    text = u.get("text", "")
                elif u.get("type") == "prompt" and not text:
                    text = u.get("text", "")
            out = {"type": "artifact", "text": text}
            if not text:
                status, note = "skipped", "no upstream agent output"

        outputs[nid] = out
        trace.append({"id": nid, "kind": n.kind, "label": _label(n),
                      "status": status, "note": note, "output": out})

    if not agent_ran:
        run_source = "offline"

    artifact = ""
    for nid in reversed(order):
        o = outputs.get(nid, {})
        if o.get("type") == "artifact" and o.get("text"):
            artifact = o["text"]
            break
    if not artifact:  # no output rung produced text — fall back to last completion
        for nid in reversed(order):
            o = outputs.get(nid, {})
            if o.get("type") == "completion" and o.get("text"):
                artifact = o["text"]
                break

    return {
        "ok": True,
        "source": run_source,
        "order": order,
        "rungs": trace,
        "artifact": artifact,
        "retrieved": reached_agent_snippets,
        "errors": [],
    }
