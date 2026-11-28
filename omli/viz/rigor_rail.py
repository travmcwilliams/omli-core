"""Rigor Rail viz surface — the locked, stage-by-stage guided walkthrough.

This is the S3 *surface* over the S2 Rail engine (``omli.rail``) and the S1 rigor gate
library (``omli.rigor``). It presents — never mutates — an append-only artifact chain:

    CanonicalInput -> (one WorkResult successor per lifecycle stage) -> OutcomeRecord

Two handlers back the page:

  * ``build_state()`` — one snapshot for the page: the ordered stages with their
    done/current/locked status (you cannot jump ahead), the rule(s) the current stage
    enforces, the mapped playbook-section "depth", the accumulated analysis-state, and the
    artifact chain as it stands.
  * ``advance(stage, facts)`` — the caller supplies the current stage's facts; the Rail
    engine gates them. On a violation it returns the blocked stage + the violated rules'
    messages and does NOT advance; on a pass it commits the stage (a real successor
    artifact is written) and advances.

Port note (Streamlit session-state -> stateless HTTP). The original Streamlit ``walkthrough_page.py`` keeps
the walk in ``st.session_state``; here the durable per-session state is just the ordered
list of *confirmed stage facts*. Because ``run_rail`` is a pure traversal function, every
request REBUILDS the artifact chain deterministically by replaying that confirmed prefix
over a stage-truncated copy of the ruleset — so ``run_rail`` is simultaneously the gate and
the successor-writer, and nothing here re-implements lineage stamping. The terminal
``OutcomeRecord`` is only surfaced once every stage is confirmed (the walk is complete).

DS specifics live in DATA, not here: stage names + gate rules come from the pack
(``packs/ds_methodology.example.yaml``) and the teaching "depth" is read from the committed
playbook files. This module only knows the generic shape "present the gated chain".
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from omli.artifacts import ArtifactStore, Provenance, new_artifact
from omli.rail import replay_state, run_rail
from omli.rigor import RuleSet, RuleSetMetadata, load_rules

_REPO = Path(__file__).resolve().parents[2]

# Pack + playbook are DATA. Module-level so tests can monkeypatch the pack path; read at
# call time (not import) so an override takes effect.
PACK_PATH = _REPO / "packs" / "ds_methodology.example.yaml"
PLAYBOOK_DIR = _REPO / "notebooks" / "playbook"
PLAYBOOK_OVERVIEW = _REPO / "notebooks" / "ds_methodology_playbook.md"

# Presentation-only map: lifecycle stage -> the playbook file whose section teaches it.
# This is NOT a gate (gates live in the pack); it fills the "depth" panel for EVERY stage,
# including the ones with no mechanical gate. Each stage's rule-referenced playbook files
# are additionally derived from the pack itself (see ``_stage_rules``).
STAGE_PLAYBOOK: dict[str, Path] = {
    "frame": PLAYBOOK_OVERVIEW,
    "eda": PLAYBOOK_DIR / "2_eda_and_visualization.md",
    "inferential_stats": PLAYBOOK_DIR / "3_inferential_stats_hypothesis_testing.md",
    "feature_eng": PLAYBOOK_DIR / "4_clustering_unsupervised.md",
    "model": PLAYBOOK_DIR / "6_supervised_ml.md",
    "evaluate": PLAYBOOK_DIR / "6_supervised_ml.md",
    "interpret": PLAYBOOK_DIR / "5_dimreduction_pca_tsne_networks.md",
}

# Design invariant D2 — rendered on the page so "gates passed" is never read as "correct".
D2_NOTE = (
    "Gates attest to process rigor, not to the correctness of a conclusion. A "
    "passed-gates analysis is methodologically clean, never scientifically true — "
    "the machine attests to process; the human owns the conclusion."
)

# Generic (non-domain) identity for the root CanonicalInput this surface seeds.
_SURFACE_AGENT = "RigorRailSurface"
_ROOT_SOURCE = "src://rigor-rail"


# --------------------------------------------------------------------------- session

class RailSession:
    """One interactive walk. The ONLY durable state is the ordered confirmed stage facts;
    the artifact chain is rebuilt from it deterministically each request (see module doc)."""

    def __init__(self) -> None:
        self.confirmed: list[tuple[str, dict[str, Any]]] = []


_SESSIONS: dict[str, RailSession] = {}
_LOCK = threading.Lock()


def _session(session_id: str) -> RailSession:
    with _LOCK:
        s = _SESSIONS.get(session_id)
        if s is None:
            s = RailSession()
            _SESSIONS[session_id] = s
        return s


# --------------------------------------------------------------------------- engine drive

def _load_rules() -> RuleSet:
    return load_rules(PACK_PATH)


def _truncated(rules: RuleSet, n: int) -> RuleSet:
    """A copy of ``rules`` whose lifecycle is the first ``n`` stages — so ``run_rail`` walks
    exactly the confirmed prefix. Immutable-per-version discipline is untouched: this is a
    read-only projection, never a written-back edit of the catalog."""
    m = rules.metadata
    meta = RuleSetMetadata(
        catalog_id=m.catalog_id,
        version=m.version,
        authored_at=m.authored_at,
        authored_by=m.authored_by,
        status=m.status,
        stages=tuple(m.stages[:n]),
        description=m.description,
    )
    return RuleSet(metadata=meta, rules=rules.rules)


def _seed_root(store: ArtifactStore, rules: RuleSet):
    root = new_artifact(
        "CanonicalInput",
        {"analysis": "ds-rail", "source_refs": [_ROOT_SOURCE]},
        Provenance(
            agent=_SURFACE_AGENT,
            pack_name=rules.metadata.catalog_id,
            pack_version=rules.metadata.version,
            source_refs=(_ROOT_SOURCE,),
        ),
    )
    store.write(root)
    return root


def _replay(rules: RuleSet, confirmed: list[tuple[str, dict[str, Any]]]):
    """Rebuild the chain for a confirmed prefix. Returns (store, root, run).

    ``run`` is the ``RailRun`` for the prefix (or None when nothing is confirmed yet). The
    prefix always passes (each stage was gated when it was confirmed), so this seals a
    provisional OutcomeRecord — surfaced only when the prefix IS the whole lifecycle."""
    store = ArtifactStore()
    root = _seed_root(store, rules)
    run = None
    if confirmed:
        tr = _truncated(rules, len(confirmed))
        facts = {stage: dict(f) for stage, f in confirmed}
        run = run_rail(root, facts, store, rules=tr)
    return store, root, run


# --------------------------------------------------------------------------- presentation

def _playbook_depth(stage: str) -> dict[str, Any]:
    """The teaching "depth" for a stage: the mapped playbook file's title + intro prose,
    read from the committed corpus (best-effort — a missing file degrades to empty)."""
    path = STAGE_PLAYBOOK.get(stage)
    if path is None or not path.exists():
        return {"file": "", "title": "", "text": ""}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return {"file": "", "title": "", "text": ""}
    title = ""
    body: list[str] = []
    started = False
    for ln in lines:
        s = ln.strip()
        if not title and s.startswith("# "):
            title = s[2:].strip()
            started = True
            continue
        if not started:
            continue
        if s.startswith("## ") or s == "---":
            if body:
                break
            continue
        if s.startswith(("```", ">", "|")):
            continue
        if s:
            body.append(s)
        if sum(len(b) for b in body) > 700:
            break
    try:
        rel = str(path.relative_to(_REPO)).replace("\\", "/")
    except ValueError:
        rel = path.name
    return {"file": rel, "title": title, "text": " ".join(body).strip()}


def _stage_rules(rules: RuleSet, stage: str) -> list[dict[str, Any]]:
    """The gate rule(s) a stage enforces — the human message + its playbook citation."""
    return [
        {"rule_id": r.rule_id, "message": r.message, "playbook_ref": r.playbook_ref}
        for r in rules.for_stage(stage)
    ]


def _stage_debates(stage: str) -> list[dict[str, Any]]:
    """The methodology debate(s) whose topic maps to this Rail stage — the link between the
    do-it Rail (this surface) and the reason-about-it theater (Product 2).

    The mapping is DATA-sourced, not hardcoded: a methodology question carries a playbook
    citation (``playbook_ref``, pack DATA) and an ``atlas_node``; a Rail stage maps to a
    playbook file via ``STAGE_PLAYBOOK``. A debate is "related to" a stage when they cite the
    SAME playbook section. So the k-selection debate (cited to the clustering playbook) surfaces
    on the ``feature_eng`` stage (also mapped to that playbook), and the outlier debate (EDA
    playbook) surfaces on ``eda`` — with no data-science concept named in this module, only the
    generic notion "same playbook section". The link opens the streaming debate route keyed by
    the atlas node (``?node=<id>``), the reachable path a judgment node already exposes."""
    target = STAGE_PLAYBOOK.get(stage)
    if target is None:
        return []
    try:
        target_rel = str(target.relative_to(_REPO)).replace("\\", "/")
    except ValueError:
        target_rel = target.name
    try:
        from omli.theater.methodology import load_methodology
        mpack = load_methodology()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for q in mpack.questions.values():
        ref = (q.playbook_ref or "").replace("\\", "/").strip()
        if not ref or ref != target_rel:
            continue
        stream = (f"/api/theater/methodology/stream?node={q.atlas_node}"
                  if q.atlas_node else f"/api/theater/methodology/stream?question={q.id}")
        out.append({
            "id": q.id,
            "title": q.title or (q.text[:80].strip()),
            "atlas_node": q.atlas_node,
            "playbook_ref": ref,
            "stream": stream,
        })
    return out


def _stage_fields(rules: RuleSet, stage: str) -> list[dict[str, Any]]:
    """The facts a stage's rules read, as form controls (derived from the pack predicates):
    truthy/falsy -> a boolean toggle, in/not_in -> a select over the allowed values,
    eq/ne -> a text field. Purely a UI convenience; the API accepts any facts dict."""
    order: list[str] = []
    seen: dict[str, dict[str, Any]] = {}
    for r in rules.for_stage(stage):
        for pred in tuple(r.applies_when) + tuple(r.precondition):
            if pred.field in seen:
                if pred.op in ("in", "not_in") and isinstance(pred.value, list):
                    opts = seen[pred.field].get("options") or []
                    for v in pred.value:
                        if v not in opts:
                            opts.append(v)
                    seen[pred.field]["options"] = opts
                continue
            if pred.op in ("truthy", "falsy"):
                control, options = "bool", None
            elif pred.op in ("in", "not_in"):
                control, options = "select", list(pred.value or [])
            else:
                control, options = "text", None
            seen[pred.field] = {
                "field": pred.field,
                "control": control,
                "op": pred.op,
                "options": options,
                "expected": pred.value if pred.op in ("eq", "ne") else None,
                "help": r.message,
            }
            order.append(pred.field)
    return [seen[f] for f in order]


def _chain_view(store: ArtifactStore, complete: bool) -> list[dict[str, Any]]:
    """The artifact chain for the page: CanonicalInput -> per-stage WorkResults ->
    OutcomeRecord. The provisional OutcomeRecord of an in-progress prefix is withheld until
    the walk is complete, so 'sealed' means 'every stage confirmed'."""
    out: list[dict[str, Any]] = []
    for a in store.all():
        if a.kind == "OutcomeRecord" and not complete:
            continue
        node = {
            "id": a.id[:8],
            "kind": a.kind,
            "stage": a.payload.get("stage"),
            "facts": dict(a.payload.get("facts") or {}),
            "predecessors": [p[:8] for p in a.provenance.predecessor_ids],
            "agent": a.provenance.agent,
            "pack_version": a.provenance.pack_version,
        }
        out.append(node)
    return out


def _snapshot(session_id: str) -> dict[str, Any]:
    rules = _load_rules()
    stages = list(rules.metadata.stages)
    session = _session(session_id)
    confirmed = session.confirmed
    idx = len(confirmed)
    complete = idx >= len(stages)

    store, root, _run = _replay(rules, confirmed)
    accumulated = replay_state(store, root.id)

    stage_view = []
    for i, stage in enumerate(stages):
        status = "done" if i < idx else ("current" if i == idx and not complete else "locked")
        stage_view.append({"stage": stage, "status": status})

    current = None if complete else stages[idx]
    panel = None
    if current is not None:
        panel = {
            "stage": current,
            "rules": _stage_rules(rules, current),
            "fields": _stage_fields(rules, current),
            "playbook": _playbook_depth(current),
            "debates": _stage_debates(current),
        }

    return {
        "pack": {"catalog_id": rules.metadata.catalog_id, "version": rules.metadata.version,
                 "status": rules.metadata.status},
        "d2_note": D2_NOTE,
        "stages": stage_view,
        "current": panel,
        "complete": complete,
        "accumulated_state": accumulated,
        "chain": _chain_view(store, complete),
    }


# --------------------------------------------------------------------------- handlers

def build_state(session_id: str = "default") -> dict[str, Any]:
    """One snapshot for the page — see module docstring."""
    return _snapshot(session_id)


def advance(
    *,
    stage: str = "",
    facts: Optional[Mapping[str, Any]] = None,
    reset: bool = False,
    session_id: str = "default",
) -> dict[str, Any]:
    """Gate the current stage's facts through the Rail engine, then advance on a pass.

    On a gate violation: ``advanced`` is False, ``blocked`` is True, and the violated rules
    (id + message + playbook_ref) are surfaced — the session does NOT advance and no
    successor is committed. On a pass: the stage is committed (a WorkResult successor is
    written into the rebuilt chain) and the walk advances. The full snapshot rides along so
    the page re-renders from one call.
    """
    session = _session(session_id)
    if reset:
        session.confirmed = []
        if not stage:
            return {"ok": True, "advanced": False, "blocked": False, "reset": True,
                    **_snapshot(session_id)}

    rules = _load_rules()
    stages = list(rules.metadata.stages)
    idx = len(session.confirmed)
    if idx >= len(stages):
        return {"ok": True, "advanced": False, "blocked": False,
                "message": "walk already complete", **_snapshot(session_id)}

    current = stages[idx]
    # No jumping ahead: an explicit stage must be the current one.
    if stage and stage != current:
        return {"ok": False, "advanced": False, "blocked": False,
                "error": f"cannot act on {stage!r}; the current stage is {current!r}",
                **_snapshot(session_id)}

    submitted = dict(facts or {})
    trial = session.confirmed + [(current, submitted)]
    # run_rail over the trial prefix is BOTH the gate and the successor-writer.
    tr = _truncated(rules, len(trial))
    store = ArtifactStore()
    root = _seed_root(store, rules)
    run = run_rail(root, {s: dict(f) for s, f in trial}, store, rules=tr)

    if run.status == "blocked":
        violations = []
        for rid in run.blocked_violations:
            try:
                r = rules.get(rid)
                violations.append({"rule_id": rid, "message": r.message,
                                   "playbook_ref": r.playbook_ref})
            except KeyError:
                violations.append({"rule_id": rid, "message": rid, "playbook_ref": ""})
        return {"ok": True, "advanced": False, "blocked": True,
                "blocked_stage": run.blocked_stage, "violations": violations,
                **_snapshot(session_id)}

    # Passed — commit the stage and advance.
    session.confirmed = trial
    return {"ok": True, "advanced": True, "blocked": False,
            "advanced_stage": current, **_snapshot(session_id)}
