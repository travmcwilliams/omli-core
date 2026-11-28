"""Roadmap creator — expand one roadmap branch into detail + sub-branches.

The roadmap canvas (warehouse/roadmap.html) renders a horizontal tree: the
goal at the left, phases branching right, each branch expandable into further
branches. Every expansion is ONE model call through the same injectable
``Generate`` seam as `expand.py`, grounded in the OMLi corpus via
`retrieve()`, and degrades to a deterministic offline expansion so a click
never stalls. The caller can tell which path ran via the returned ``source``.

A roadmap persists as an ordinary MindMap board (store.py / the save route):
tree structure rides ``MindNode.meta.roadmap`` ({parent, order, detail,
collapsed}), and parent->child links are real `elaboration` edges so the
board interpreter and spec exporter still see the structure.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from omli.mindmap.expand import Generate, _default_generate
from omli.mindmap.icon import icon_for
from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError

# Sub-branch glyph vocabulary offered to the model (mirrors expand.py's list).
_GLYPHS = ("phase", "task", "milestone", "risk", "data", "model", "metric", "question")
_GLYPH_SET = set(_GLYPHS)

# One-line definition + phrasing contract per glyph. An 8B model sprinkles
# bare labels at random; definitions are what make the chips semantic.
_GLYPH_GUIDE = (
    "  phase     - a stage of work; noun phrase (\"Design the approach\")\n"
    "  task      - one concrete action; starts with a verb (\"Build the reader\")\n"
    "  milestone - a verifiable state of done (\"First record flows end to end\")\n"
    "  risk      - what could go wrong, phrased as the failure mode\n"
    "  data      - an input, dataset, or artifact this branch needs\n"
    "  model     - an ML/system model or algorithm choice\n"
    "  metric    - a measurable quantity with target/direction (\"p95 < 200ms\")\n"
    "  question  - an open question; MUST end with \"?\""
)

_FEWSHOT = (
    "GOOD children for branch \"Evaluate popular digital whiteboards\":\n"
    '  [{"text":"Shortlist 5 platforms by adoption","glyph":"task"},\n'
    '   {"text":"Score each on hotkey coverage","glyph":"metric"},\n'
    '   {"text":"Which support offline use?","glyph":"question"},\n'
    '   {"text":"Comparison matrix published","glyph":"milestone"}]\n'
    "BAD children (rejected — sideways paraphrases of other branches, not\n"
    "sub-steps): \"Explore cutting-edge whiteboard features\", \"Research\n"
    "industry trends\", \"Assess usability of popular tools\""
)


def _build_prompt(goal: str, path: list[str], text: str,
                  snippets: list[dict[str, Any]], n: int,
                  avoid: Optional[list[str]] = None) -> str:
    context = "\n".join(
        f"- [{s['title']}] {s['snippet']}" for s in snippets
    ) or ("- (no corpus grounding found — draw on general knowledge; "
          "do not invent OMLi specifics)")
    trail = " > ".join([goal, *path]) if path else goal
    avoid_block = ""
    if avoid:
        listed = "\n".join(f"- {a}" for a in avoid[:40])
        avoid_block = (
            "BRANCHES ALREADY ON THE ROADMAP (do NOT duplicate or paraphrase "
            f"any of these):\n{listed}\n\n"
        )
    return (
        "You are a roadmap copilot inside OMLi, a local-first AI platform. "
        "The user is building a project roadmap as a horizontal tree: the goal "
        "on the left, phases and workstreams branching right. They clicked one "
        "branch to expand it.\n\n"
        f"ROADMAP GOAL:\n{goal}\n\n"
        f"BRANCH PATH (root to clicked node):\n{trail}\n\n"
        f"CLICKED BRANCH:\n{text}\n\n"
        f"{avoid_block}"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        "DECOMPOSITION RULES:\n"
        "- every child is a strictly narrower sub-step of the clicked branch\n"
        "- together the children are sufficient to complete the branch\n"
        "- order them by execution (gather -> build -> verify -> deliver)\n"
        "- vary the work type; do not emit a list of look-at-stuff synonyms\n"
        "  (evaluate/assess/research/explore/analyze)\n\n"
        f"GLYPH VOCABULARY (pick the one that fits the phrasing contract):\n{_GLYPH_GUIDE}\n\n"
        f"{_FEWSHOT}\n\n"
        "Reply with ONLY a JSON object with keys:\n"
        '  "detail"   - 2-3 concrete sentences: what this branch entails, its\n'
        "               deliverable, and what done looks like\n"
        f'  "children" - an array of exactly {n} sub-branches, each an object with:\n'
        '      "text"  - the sub-branch title, max 8 words, in doing order\n'
        f'      "glyph" - one of: {", ".join(_GLYPHS)}\n'
        'Example: {"detail":"Stand up the ingest path...","children":'
        '[{"text":"Define the canonical schema","glyph":"task"}]}\n'
        "JSON:"
    )


def _extract_json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _clean_child(obj: Any) -> Optional[dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    text = " ".join(str(obj.get("text", "")).split()).strip()
    if not text:
        return None
    glyph = str(obj.get("glyph", "")).strip().lower()[:16]
    if glyph not in _GLYPH_SET:      # unknown chips render as noise — coerce
        glyph = "task"
    if glyph == "question" and not text.rstrip().endswith("?"):
        text = text.rstrip(".! ") + "?"
    return {"text": text[:120], "glyph": glyph, "icon": icon_for(text, glyph)}


_STOPWORDS = frozenset(
    "a an the of in on for to with and or is are be this that our its it".split())


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _STOPWORDS}


def _is_duplicate(text: str, seen: list[set[str]]) -> bool:
    """Near-duplicate check: high token overlap (Jaccard) or containment.

    Catches the paraphrase failure mode ('Assess mouse and hotkey options' vs
    'Assess usability of popular mouse and hotkey tools') that exact-match
    dedup misses.
    """
    t = _tokens(text)
    if not t:
        return True
    for s in seen:
        if not s:
            continue
        inter = len(t & s)
        if inter / len(t | s) >= 0.6 or inter / min(len(t), len(s)) >= 0.7:
            return True
    return False


def _offline_expansion(goal: str, path: list[str], text: str,
                       snippets: list[dict[str, Any]], n: int) -> dict[str, Any]:
    """Deterministic, model-free branch expansion so the roadmap never stalls.

    Root expansions (empty path) get the classic phase spine; deeper branches
    get next-step templates keyed to the branch text, topped with a grounded
    corpus association when retrieval found one.
    """
    n = max(1, int(n))
    if not path:
        phases = [
            ("Discover & scope", "phase"), ("Design the approach", "phase"),
            ("Build the core", "phase"), ("Validate & harden", "phase"),
            ("Launch & operate", "phase"), ("Measure & iterate", "metric"),
        ]
    else:
        phases = [
            (f"First concrete step for {text}", "task"),
            (f"Define done for {text}", "milestone"),
            (f"Biggest risk in {text}", "risk"),
            (f"Data or inputs {text} needs", "data"),
            (f"Validate {text} end to end", "task"),
            (f"Metric that proves {text}", "metric"),
        ]
    children = [
        {"text": t[:120], "glyph": g, "icon": icon_for(t, g)} for t, g in phases[:n]
    ]
    if snippets and len(children) < n + 1 and path:
        title = snippets[0].get("title") or "related work"
        t = f"Reuse {title}"
        children.append({"text": t[:120], "glyph": "data", "icon": icon_for(t, "data")})
    detail = (
        f"Branch of the roadmap toward: {goal}. "
        f"Break '{text}' into the steps below, name an owner and a deliverable "
        "for each, and define what done looks like before starting."
    )
    return {"detail": detail, "children": children[:n]}


def expand_branch(
    goal: str,
    text: str,
    *,
    path: Optional[list[str]] = None,
    n: int = 4,
    avoid: Optional[list[str]] = None,
    generate: Optional[Generate] = None,
    root=None,
) -> dict[str, Any]:
    """Return branch detail plus ``n`` sub-branches for one roadmap node.

    ``avoid`` is the caller's list of titles already on the roadmap (the
    clicked node's siblings + existing children); the model is told not to
    duplicate them and near-duplicates are dropped server-side too.

    Shape: {"detail": str,
            "children": [{text, glyph, icon} x n],
            "retrieved": [{source, title, snippet, score}],
            "source": "model" | "offline"}
    """
    goal = (goal or "").strip()
    text = (text or "").strip() or goal
    path = [str(p).strip() for p in (path or []) if str(p).strip()]
    avoid = [" ".join(str(a).split()).strip() for a in (avoid or [])]
    avoid = [a for a in avoid if a][:40]
    n = max(1, min(8, int(n or 4)))
    if not goal and not text:
        return {"detail": "", "children": [], "retrieved": [], "source": "offline"}
    if not goal:
        goal = text

    query = f"{goal} {text}".strip()
    snippets = retrieve(query, k=5, root=root)

    # the clicked branch itself is never a valid child either
    seen_tokens = [_tokens(a) for a in avoid] + [_tokens(text)]

    gen = generate or _default_generate()
    try:
        completion = gen(_build_prompt(goal, path, text, snippets, n, avoid=avoid))
        parsed = _extract_json_object(completion)
        detail = " ".join(str(parsed.get("detail", "")).split()).strip()[:600]
        raw_children = parsed.get("children")
        children = []
        for obj in raw_children if isinstance(raw_children, list) else []:
            c = _clean_child(obj)
            if not c:
                continue
            if _is_duplicate(c["text"], seen_tokens):
                continue                     # paraphrase of an existing branch
            seen_tokens.append(_tokens(c["text"]))
            children.append(c)
        if detail and children:
            # partial list -> top up deterministically rather than failing
            if len(children) < n:
                filler = _offline_expansion(goal, path, text, snippets, n)["children"]
                for f in filler:
                    if len(children) >= n:
                        break
                    if not _is_duplicate(f["text"], seen_tokens):
                        seen_tokens.append(_tokens(f["text"]))
                        children.append(f)
            return {"detail": detail, "children": children[:n],
                    "retrieved": snippets, "source": "model"}
    except ModelError:
        pass
    except Exception:
        pass
    offline = _offline_expansion(goal, path, text, snippets, n)
    return {**offline, "retrieved": snippets, "source": "offline"}
