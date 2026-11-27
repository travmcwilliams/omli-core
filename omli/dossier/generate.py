"""Generate a full project dossier: SRS, plans, CI/CD, market analysis, blog, branding, deck.

This is the dossier "agent". For each project it gathers the hub's own knowledge
(:mod:`omli.dossier.sources`), then produces every document — preferring a reachable model
for the prose (:mod:`omli.dossier.prompts`) and always falling back to a complete
deterministic builder (:mod:`omli.dossier.builders`) so an offline run still yields a full
dossier. The PowerPoint deck is written natively with the stdlib writer
(:mod:`omli.dossier.pptx`). All output lands under the hub at ``var/dossiers/<id>/`` —
hub-owned and regenerable; no other repo is touched.

The model seam reuses the governed genesis chooser (Claude CLI when a goal is hard and the
CLI is present, else local Ollama, else deterministic fallback).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from omli.dossier import builders, prompts
from omli.dossier.pptx import write_pptx
from omli.dossier.sources import NoInputError, ProjectFacts, gather_facts

Generate = Callable[[str], str]

# Prose documents: (filename, ask-builder, deterministic-builder). Order = INDEX order.
_PROSE_DOCS = [
    ("SRS.md", prompts.srs_ask, builders.build_srs),
    ("PROJECT_PLAN.md", prompts.project_plan_ask, builders.build_project_plan),
    ("TEST_PLAN.md", prompts.test_plan_ask, builders.build_test_plan),
    ("SUSTAINMENT_PLAN.md", prompts.sustainment_plan_ask, builders.build_sustainment_plan),
    ("CICD_PIPELINE.md", prompts.cicd_ask, builders.build_cicd),
    ("MARKET_ANALYSIS.md", prompts.market_analysis_ask, builders.build_market_analysis),
    ("BLOG_POST.md", prompts.blog_post_ask, builders.build_blog_post),
    ("BRANDING.md", prompts.branding_ask, builders.build_branding),
]

# Structurally exact document — always deterministic, no model ask.
_DETERMINISTIC_DOCS = [
    ("OMLI_CONTEXT_REQUIREMENTS.md", builders.build_omli_context_requirements),
]


@dataclass
class DossierResult:
    """Where a dossier was written and how each document was produced."""

    project: str
    directory: Path
    files: List[str] = field(default_factory=list)
    model_docs: List[str] = field(default_factory=list)   # produced by a model
    template_docs: List[str] = field(default_factory=list)  # produced by the fallback
    model_id: str = ""
    used_model: bool = False

    def to_dict(self) -> dict:
        return {
            "project": self.project,
            "directory": str(self.directory),
            "files": self.files,
            "model_docs": self.model_docs,
            "template_docs": self.template_docs,
            "model_id": self.model_id,
            "used_model": self.used_model,
        }


def _strip_fence(text: str) -> str:
    """Drop a single wrapping ``` fence if the model wrapped the whole document."""
    out = (text or "").strip()
    out = re.sub(r"^```[a-zA-Z]*\n", "", out)
    out = re.sub(r"\n```$", "", out)
    return out.strip()


# Meta-responses a model may return instead of the document (asking for the brief,
# refusing, or acknowledging the system prompt). These must never be written as a doc.
_REFUSAL = re.compile(
    r"\b(i don'?t see|i do not see|no (actual )?(brief|task|document|request)|"
    r"paste the brief|provide (the|a) brief|i need you to provide|i'?ll need you to|"
    r"please (provide|share|paste)|there'?s no (task|brief|document|request)|"
    r"i'?m unable to|i cannot (write|produce)|as an ai)\b",
    re.IGNORECASE,
)


def _is_valid_doc(text: str, min_len: int = 200) -> bool:
    """A plausible generated document: long enough, has a markdown heading, not a refusal.

    Every dossier ask requests markdown starting at a heading, so a heading-less or
    refusal-shaped reply is a meta-response and is rejected in favor of the next
    generator (or the deterministic template).
    """
    if len(text) < min_len:
        return False
    if _REFUSAL.search(text[:800]):
        return False
    if not re.search(r"(?m)^#{1,6}\s", text):  # no markdown heading anywhere
        return False
    return True


def _invoke(generate: Generate, ask: str) -> tuple[str, Optional[str]]:
    """Call one generator. Returns ('ok', text) | ('short', None) | ('error', None).

    'error' means the generator itself failed (unreachable, CLI non-zero) and should be
    dropped for the rest of this project; 'short' means it produced an implausible or
    refusal-shaped result and the next generator (or the template) should be tried instead.
    """
    try:
        out = _strip_fence(generate(ask))
    except Exception:
        return "error", None
    return ("ok", out) if _is_valid_doc(out) else ("short", None)


def _resolve_generators(facts: ProjectFacts, offline: bool) -> List[tuple[str, Generate]]:
    """Ordered prose generators, most-preferred first.

    Preference: the **Claude CLI** (subscription, no metered API — best prose) when it is on
    PATH, then the governed local model (Ollama) as a resilient fallback, then nothing
    (deterministic templates). Empty when offline or no model is reachable.
    """
    if offline:
        return []
    try:
        from omli.genesis.model import ModelChoice, choose_model, get_generate
    except Exception:
        return []

    gens: List[tuple[str, Generate]] = []

    # 1) Prefer the Claude CLI. get_generate re-checks that `claude` is actually on PATH and
    #    returns None if not, so this is safe even when the CLI is absent.
    claude = get_generate(ModelChoice(
        model_id="claude", adapter="claude-cli", escalated=True,
        reason="dossier prefers the Claude CLI for prose", available=True))
    if claude is not None:
        gens.append(("claude", claude))

    # 2) Local Ollama fallback via the governed chooser. A short, bounded goal keeps
    #    choose_model on the LOCAL model (we already hold Claude as the escalation path).
    try:
        local = choose_model({"name": facts.name, "id": facts.id, "type": "product",
                              "goal": facts.name, "constraints": "local-first"})
        local_gen = get_generate(local)
    except Exception:
        local, local_gen = None, None
    if local_gen is not None and local is not None and local.adapter != "claude-cli":
        gens.append((local.model_id, local_gen))

    return gens


def dossier_dir(project: str, hub: Path) -> Path:
    return Path(hub) / "var" / "dossiers" / project


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content.endswith("\n") else content + "\n",
                    encoding="utf-8", newline="")


def _index(facts: ProjectFacts, entries: List[tuple[str, str]]) -> str:
    """A README/INDEX linking every artifact in the dossier."""
    rows = "\n".join(f"| [{label}]({fname}) | `{fname}` |" for fname, label in entries)
    return f"""# {facts.name} — Project Dossier

> {facts.summary or f'{facts.name} — an OMLi-governed project.'}

Generated by `python -m omli.dossier` from OMLi's own knowledge of this project
(roadmap {facts.completion}% complete). Regenerate to refresh.

| Document | File |
|----------|------|
{rows}

_All documents are hub-owned and regenerable; edit the project + roadmap, re-ingest,
then regenerate rather than hand-editing these files._
"""


def generate_dossier(project: str, store, hub: Path, *,
                     generate: Optional[Generate] = None,
                     offline: bool = False) -> DossierResult:
    """Build and write the complete dossier for one project.

    Raises :class:`NoInputError` when the project has never been ingested. ``generate``
    overrides the model seam (used by tests); otherwise the governed chooser is used unless
    ``offline`` is set.
    """
    facts = gather_facts(project, store, hub)

    # An explicit `generate` (tests) is a single generator; otherwise resolve the ordered
    # preference (Claude CLI → local Ollama → templates).
    if generate is not None:
        generators: List[tuple[str, Generate]] = [("custom", generate)]
    else:
        generators = _resolve_generators(facts, offline)

    out_dir = dossier_dir(project, hub)
    result = DossierResult(project=project, directory=out_dir)

    index_entries: List[tuple[str, str]] = []
    models_used: List[str] = []
    dead: set[str] = set()  # generators that errored — skipped for the rest of this project

    for fname, ask_fn, build_fn in _PROSE_DOCS:
        label = fname.replace(".md", "").replace("_", " ").title()
        ask = ask_fn(facts)
        text: Optional[str] = None
        for gl, gen in generators:
            if gl in dead:
                continue
            status, out = _invoke(gen, ask)
            if status == "ok":
                text = out
                if gl not in models_used:
                    models_used.append(gl)
                break
            if status == "error":
                dead.add(gl)  # this model is down for this project — fall through
        if text is not None:
            result.model_docs.append(fname)
        else:
            text = build_fn(facts)
            result.template_docs.append(fname)
        _write(out_dir / fname, text)
        result.files.append(fname)
        index_entries.append((fname, label))

    result.model_id = ", ".join(models_used)
    result.used_model = bool(models_used)

    for fname, build_fn in _DETERMINISTIC_DOCS:
        label = fname.replace(".md", "").replace("_", " ").title()
        _write(out_dir / fname, build_fn(facts))
        result.template_docs.append(fname)
        result.files.append(fname)
        index_entries.append((fname, label))

    # PowerPoint deck — always native, always deterministic (structurally exact).
    slides = builders.build_deck(facts)
    write_pptx(out_dir / "deck.pptx", facts.name, slides)
    result.files.append("deck.pptx")
    result.template_docs.append("deck.pptx")
    index_entries.append(("deck.pptx", "Overview Deck (PowerPoint)"))

    _write(out_dir / "INDEX.md", _index(facts, index_entries))
    result.files.append("INDEX.md")

    return result


def generate_all(store, hub: Path, *, offline: bool = False) -> List[DossierResult]:
    """Generate a dossier for every ingested project."""
    from omli.context.generate import ingested_projects
    results: List[DossierResult] = []
    for name in ingested_projects(store):
        try:
            results.append(generate_dossier(name, store, hub, offline=offline))
        except NoInputError:
            continue
    return results
