"""Dump-sort — split a raw brain-dump into items and PROPOSE a pool for each (the gate sandwich,
Primitive 2), then stage the human-confirmed items into a durable review queue (Primitives 3/4).

  pre  : split the dump into items; per item, deterministically score the pool taxonomy's
         match_hints, seed tag candidates from the Tag Registry, default phi to the pack floor.
  call : one generate() per item — the local Ollama seam — proposing pool, phi (core|explore),
         a short label, tags from the closed registry set, and a project from the known list.
  post : validate pool against the pack (else the deterministic candidate, else default_pool),
         phi against {core,explore}, tags against the registry allow-set, project against the
         known list; clamp the label. If the model is silent, a deterministic proposal is still
         produced so every item sorts.

Nothing here writes to a pool's real destination. `stage_items` writes each confirmed item as a
CanonicalInput (the review queue) — a later promote step turns those into roadmap/context edits.
The stamp is only ever a SUGGESTION; the human confirms before staging (Primitive 5).
"""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

import yaml

from omli.artifacts import Artifact, ArtifactStore, Provenance, new_artifact
from omli.dump.tags import TagRegistryView, load_registry_view

Generate = Callable[[str], str]
# The deterministic retrieval seam (omli.viz.rag_inline / omli.mindmap.retrieve shape):
# (query, k=...) -> [{source, title, snippet, score}]. None = no retrieval (pure offline).
Retrieve = Callable[..., list]

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PACK = _ROOT / "packs" / "intake_pools.yaml"
_DEFAULT_STORE = "var/artifacts.jsonl"
_DEFAULT_MODEL = "llama3.1:8b"
_AGENT = "DumpSort"
_PACK_NAME = "intake_pools"
_LABEL_CLAMP = 80
# How many per-item model calls sort_dump keeps in flight. Measured against one local
# Ollama: 4 workers sorted 8 notes 3.2x faster than sequentially, 8 workers only 2.5x —
# past ~4 the model server oversubscribes and each call slows more than the fan-out wins.
_SORT_WORKERS = 4


@dataclass(frozen=True)
class Pool:
    id: str
    label: str
    description: str
    match_hints: tuple[str, ...]
    backlog: bool = False    # True -> confirmed items also route into the project backlog


@dataclass(frozen=True)
class PoolTaxonomy:
    taxonomy_version: str
    pools: tuple[Pool, ...]
    phi: tuple[str, ...]
    default_pool: str
    default_phi: str
    max_tags: int

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.pools)

    @property
    def backlog_ids(self) -> tuple[str, ...]:
        """Ids of the pools whose confirmed items feed a project backlog (pack-flagged)."""
        return tuple(p.id for p in self.pools if p.backlog)

    def candidate(self, text: str) -> Optional[str]:
        """Deterministic pre-gate: the pool whose match_hints most overlap the text, or None."""
        hay = (text or "").lower()
        best_id, best_score = None, 0
        for p in self.pools:
            score = sum(1 for h in p.match_hints if h and h in hay)
            if score > best_score:
                best_id, best_score = p.id, score
        return best_id


def load_pools(path: str | Path | None = None) -> PoolTaxonomy:
    """Load the pool taxonomy pack (DATA). Fails loud if it is malformed (default-deny)."""
    p = Path(path) if path else _DEFAULT_PACK
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "pools" not in data:
        raise ValueError(f"intake pools pack {p}: needs a 'pools' list")
    pools: list[Pool] = []
    for item in data.get("pools") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        pools.append(Pool(
            id=str(item["id"]),
            label=str(item.get("label", item["id"])),
            description=str(item.get("description", "")),
            match_hints=tuple(str(h).lower() for h in (item.get("match_hints") or [])),
            backlog=bool(item.get("backlog", False)),
        ))
    if not pools:
        raise ValueError(f"intake pools pack {p}: 'pools' is empty")
    phi = tuple(str(x) for x in (data.get("phi") or ["core", "explore"]))
    default_pool = str(data.get("default_pool") or pools[-1].id)
    return PoolTaxonomy(
        taxonomy_version=str((data.get("metadata") or {}).get("taxonomy_version", "")),
        pools=tuple(pools),
        phi=phi,
        default_pool=default_pool if default_pool in {p.id for p in pools} else pools[-1].id,
        default_phi=str(data.get("default_phi") or (phi[-1] if phi else "explore")),
        max_tags=int(data.get("max_tags", 5)),
    )


def split_dump(text: str) -> list[str]:
    """Break a raw dump into items: one per non-empty line (a blank line just separates)."""
    return [ln.strip() for ln in re.split(r"\r?\n", text or "") if ln.strip()]


def _default_generate() -> Generate:
    from omli.models.ollama import OllamaModel
    return OllamaModel(model=_DEFAULT_MODEL).generate


def _extract_json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        obj = json.loads(raw)
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _label_from(text: str) -> str:
    return " ".join((text or "").split())[:_LABEL_CLAMP] or "untitled note"


def _build_prompt(item: str, tax: PoolTaxonomy, allowed_tags: list[str],
                  seed_tags: list[str], projects: list[str]) -> str:
    pool_lines = "\n".join(f"    - {p.id}: {p.description}" for p in tax.pools)
    tags_line = ", ".join(allowed_tags) or "(none defined)"
    proj_line = ", ".join(projects) or "(none)"
    return (
        "You are a routing classifier inside OMLi, a local-first AI platform. A person dumped a "
        "raw note. Sort it into exactly one pool and label it.\n\n"
        f"NOTE:\n{item[:1200]}\n\n"
        "POOLS (choose exactly one id):\n" + pool_lines + "\n\n"
        "Reply with ONLY a JSON object with these keys:\n"
        f'  "pool"    - exactly one pool id from the list above\n'
        f'  "phi"     - one of: {", ".join(tax.phi)} (core = commit now; explore = a bet to try)\n'
        '  "label"   - a short title for the note (max 10 words)\n'
        f'  "project" - one of: [{proj_line}] or "" if it is not about a specific project\n'
        f'  "tags"    - an array chosen ONLY from: [{tags_line}]. Likely: [{", ".join(seed_tags) or "none"}]. '
        "Use [] if none fit. Do not invent tags.\n"
        'Example: {"pool":"proposed-change","phi":"core","label":"Add Slack alerts to the monitor",'
        '"project":"omli","tags":[]}\n'
        "JSON:"
    )


def _retrieval_context(item: str, retrieve: Retrieve) -> str:
    """Neighbor text for RANKING tag suggestions — deterministic retrieval, no model.

    Joins the titles/snippets that :func:`omli.viz.rag_inline.suggest` finds near the
    item. Rank-only by construction: the text feeds ``context_scores`` (capped below
    every auto threshold) and the closed registry allow-set still gate-filters the
    final tags, so retrieval can order approved tags but never invent or apply one.
    Degrades to "" on any failure — a dump sort must never die on retrieval.
    """
    try:
        from omli.viz.rag_inline import suggest as rag_suggest
        hits = rag_suggest(item, k=5, retrieve=retrieve)["results"]
    except Exception:
        return ""
    return " ".join(f"{h.get('title', '')} {h.get('snippet', '')}"
                    for h in hits if isinstance(h, Mapping))


def sort_item(
    item: str,
    *,
    tax: Optional[PoolTaxonomy] = None,
    tags_view: Optional[TagRegistryView] = None,
    projects: Iterable[str] = (),
    generate: Optional[Generate] = None,
    retrieve: Optional[Retrieve] = None,
) -> dict[str, Any]:
    """Return a validated routing proposal for one dumped item (a SUGGESTION)."""
    tax = tax or load_pools()
    tags_view = tags_view if tags_view is not None else load_registry_view()
    proj_list = [str(p) for p in projects]

    # --- PRE-GATE (deterministic) ---
    candidate = tax.candidate(item)
    context = _retrieval_context(item, retrieve) if retrieve is not None else ""
    seed_tags = tags_view.suggest(item, k=tax.max_tags, context=context)
    allowed = list(tags_view.tag_ids)
    allow_set = set(allowed)
    proj_set = set(proj_list)

    # --- MODEL CALL (one generate) ---
    proposed: dict[str, Any] = {}
    source = "offline"
    try:
        gen = generate or _default_generate()
        proposed = _extract_json_object(gen(_build_prompt(item, tax, allowed, seed_tags, proj_list)))
        if proposed:
            source = "ollama"
    except Exception:
        proposed = {}

    # --- POST-GATE (validate against pack + registry) ---
    pool = str(proposed.get("pool", "")).strip()
    if pool not in tax.ids:
        pool = candidate or tax.default_pool
    phi = str(proposed.get("phi", "")).strip().lower()
    if phi not in tax.phi:
        phi = tax.default_phi
    project = str(proposed.get("project", "")).strip()
    if project and project not in proj_set:
        project = ""
    label = str(proposed.get("label", "")).strip() or _label_from(item)
    label = label[:_LABEL_CLAMP]
    raw_tags = proposed.get("tags") if isinstance(proposed.get("tags"), list) else []
    tags: list[str] = []
    for t in [*raw_tags, *seed_tags]:                 # model tags first, then deterministic seeds
        t = str(t).strip()
        if t in allow_set and t not in tags:
            tags.append(t)
    tags = tags[: tax.max_tags]

    return {
        "text": item,
        "label": label,
        "pool": pool,
        "phi": phi,
        "project": project,
        "tags": tags,
        "suggested_tags": seed_tags,   # deterministic registry seeds, for UI highlight only
        "_provenance": {
            "source": source,
            "taxonomy_version": tax.taxonomy_version,
            "tag_registry_version": tags_view.registry_version,
            "model_id": _DEFAULT_MODEL if source == "ollama" else "",
            "deterministic_candidate": candidate or "",
        },
    }


def sort_dump(
    text: str,
    *,
    tax: Optional[PoolTaxonomy] = None,
    tags_view: Optional[TagRegistryView] = None,
    projects: Iterable[str] = (),
    generate: Optional[Generate] = None,
    retrieve: Optional[Retrieve] = None,
) -> list[dict[str, Any]]:
    """Split a raw dump and sort every item. One model call per item, up to
    ``_SORT_WORKERS`` of them in flight at once; results keep the dump's order.

    sort_item is pure per call — it only reads the taxonomy and registry views — so the
    items fan out safely. A dump is one model call per LINE, so sorting them one at a
    time made a long dump take line-count x model-latency.
    """
    tax = tax or load_pools()
    tags_view = tags_view if tags_view is not None else load_registry_view()
    proj_list = [str(p) for p in projects]
    items = split_dump(text)

    def _one(it: str) -> dict[str, Any]:
        return sort_item(it, tax=tax, tags_view=tags_view, projects=proj_list,
                         generate=generate, retrieve=retrieve)

    if len(items) < 2:
        return [_one(it) for it in items]
    with ThreadPoolExecutor(max_workers=min(_SORT_WORKERS, len(items))) as pool:
        return list(pool.map(_one, items))   # map preserves input order


def item_source_ref(pool: str, text: str) -> str:
    """Dedup key for a staged item: its pool + content hash as a ``dump://`` URI."""
    h = hashlib.sha256(f"{pool}\n{text}".encode("utf-8")).hexdigest()
    return f"dump://item/{h}"


_item_source_ref = item_source_ref   # back-compat alias for internal callers


@dataclass(frozen=True)
class StageResult:
    staged: int
    deduped: int
    artifact_ids: tuple[str, ...]


def stage_items(
    items: Iterable[Mapping[str, Any]],
    *,
    store_path: str | Path = _DEFAULT_STORE,
    pack_version: str = "",
) -> StageResult:
    """Write each confirmed item as a CanonicalInput (the review queue); idempotent per item.

    Each item is keyed by (pool, text) so re-staging the same note into the same pool is a no-op
    (the store answers "seen this?" — Primitive 3). Items still awaiting promotion to their real
    destination live here as durable, provenance-stamped artifacts.
    """
    store = ArtifactStore.from_log(store_path)
    staged: list[str] = []
    deduped = 0
    for it in items:
        text = str(it.get("text", "")).strip()
        pool = str(it.get("pool", "")).strip()
        if not text or not pool:
            continue
        ref = _item_source_ref(pool, text)
        if store.has_source(ref):
            deduped += 1
            continue
        answers = it.get("answers") if isinstance(it.get("answers"), Mapping) else {}
        payload = {
            "kind": "intake_item",
            "text": text,
            "label": str(it.get("label", "")),
            "pool": pool,
            "phi": str(it.get("phi", "")),
            "project": str(it.get("project", "")),
            "tags": [str(t) for t in (it.get("tags") or [])],
            # durable refs to any pasted/dropped images (var/suggest/…), stored beside the
            # note as provenance — never the blob itself (Primitive 3: the chain stays lean)
            "attachments": [str(a) for a in (it.get("attachments") or []) if str(a).strip()],
            "answers": {str(k): str(v) for k, v in answers.items()},   # clarify provenance
            "status": "queued",              # queued -> (later) promoted to its destination
            "source_ref": ref,
        }
        prov_hint = it.get("_provenance") if isinstance(it, Mapping) else None
        version = pack_version or (
            str(prov_hint.get("taxonomy_version", "")) if isinstance(prov_hint, Mapping) else ""
        ) or "unknown"
        provenance = Provenance(
            agent=_AGENT, pack_name=_PACK_NAME, pack_version=version, source_refs=(ref,)
        )
        art: Artifact = store.write(new_artifact("CanonicalInput", payload, provenance))
        staged.append(art.id)
    return StageResult(staged=len(staged), deduped=deduped, artifact_ids=tuple(staged))
