"""Multi-project interact — OMLi's local model reasons over selected projects together.

Given a set of selected projects (e.g. picked on the Mind's floor), gather each one's OMLi
context — what it is, its stack, its latest assessment — and have the local model propose
concrete ways they should INTERACT: shared components to reuse, data/APIs to exchange,
lessons that transfer, and cross-project actions. Generic and domain-clean; read-only.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from omli.artifacts import ArtifactStore
from omli.models.registry import load_registry

_ROOT = Path(__file__).resolve().parents[2]
_STORE = _ROOT / "var" / "artifacts.jsonl"
_REGISTRY = _ROOT / "packs" / "backlog" / "registry.yaml"


def _briefs(projects: list[str]) -> list[str]:
    if not _STORE.exists():
        return []
    store = ArtifactStore.from_log(_STORE)
    arts = {a.id: a for a in store.all()}

    def root_project(a):
        cur, seen = a, set()
        while cur is not None and cur.kind != "CanonicalInput":
            preds = tuple(getattr(cur.provenance, "predecessor_ids", ()) or ())
            if not preds or preds[0] in seen:
                return None
            seen.add(preds[0])
            cur = arts.get(preds[0])
        return cur.payload.get("project") if cur else None

    assess: dict[str, str] = {}
    for w in sorted(store.by_kind("WorkResult"), key=lambda a: a.created_at):
        p = root_project(w)
        if p:
            assess[p] = str(w.payload.get("text", ""))

    cis = {a.payload.get("project"): a.payload
           for a in store.by_kind("CanonicalInput") if a.payload.get("project")}
    out = []
    for pid in projects:
        ci = cis.get(pid)
        if not ci:
            continue
        b = [f"## {pid}", f"Languages: {', '.join(ci.get('languages') or []) or 'unknown'}"]
        if ci.get("readme"):
            b.append("README: " + str(ci["readme"])[:400])
        if ci.get("dependencies"):
            b.append("Key deps: " + ", ".join(str(d) for d in ci["dependencies"][:15]))
        if assess.get(pid):
            b.append("OMLi assessment: " + assess[pid][:400])
        out.append("\n".join(b))
    return out


def _local_model():
    reg = load_registry(_REGISTRY)
    try:
        return reg.get("llama3.1-8b")
    except KeyError:
        return next((e for e in reg if e.adapter == "ollama"), None)


def build_prompt(briefs: list[str]) -> str:
    return (
        "You are an architect over a portfolio of local software projects. Given the projects "
        "below, propose concrete ways they should INTERACT: shared components/libraries to reuse "
        "across them, data or APIs one could provide to another, lessons from one that apply to "
        "another, and 3-5 specific cross-project actions. Cite the projects by name; be concrete "
        "and avoid generic advice.\n\n" + "\n\n".join(briefs) + "\n"
    )


def interact(projects: list[str], *, generate=None) -> dict:
    """Return the local model's proposal for how the selected projects should interact."""
    projects = [p for p in dict.fromkeys(projects) if p]
    if len(projects) < 2:
        return {"ok": False, "error": "select at least 2 projects to interact"}
    briefs = _briefs(projects)
    if len(briefs) < 2:
        return {"ok": False, "error": "selected projects are not ingested"}
    prompt = build_prompt(briefs)

    if generate is not None:                       # injected for tests
        return {"ok": True, "projects": projects, "model": "test", "text": generate(prompt)}

    entry = _local_model()
    if entry is None:
        return {"ok": False, "error": "no local model registered"}
    try:
        from omli.models.ollama import generate_completion
        text, _data = generate_completion(entry, prompt, temperature=0.3, timeout_s=420)
    except Exception as exc:
        return {"ok": False, "error": f"local model unavailable: {exc}"}
    return {"ok": True, "projects": projects, "model": entry.serving_tag,
            "text": text.strip()}
