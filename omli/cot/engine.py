"""Drive a model into a downward-growing decision tree of reasoning steps.

Pipeline for one run:

    pre_gate(question)  ->  prompt the model  ->  parse steps  ->  post_gate each step
    ->  assemble the tree (depth/breadth/size capped)  ->  ThoughtTrace

The model call goes through a ``generate`` seam — ``Callable[[str], str]`` — which *any*
``omli.models.base.ModelClient.generate`` satisfies. That is what makes this
model- and connection-agnostic: echo, ollama, or a future provider all plug in here,
resolved upstream by ``omli.models.factory.make_model``. If no model is reachable, or it
returns unparseable text, we fall back to a deterministic offline decision tree so a run
always advances (the caller sees which path ran via ``ThoughtTrace.source``).
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any, Callable, Optional

from omli.cot.gates import clean_step, pre_gate, within_limits
from omli.cot.models import ROOT_KIND, ThoughtNode, ThoughtTrace
from omli.models.errors import ModelError
from omli.packs.schema import Pack

# A `generate` maps a prompt to a completion — ModelClient.generate satisfies it,
# and tests inject a stub.
Generate = Callable[[str], str]


def _build_prompt(question: str, pack: Pack) -> str:
    body = (
        f"QUESTION:\n{question}\n\n"
        "Reply with ONLY a JSON array of reasoning steps. Each step is an object:\n"
        '  "id"        - a short unique id for this step (e.g. "s1")\n'
        '  "parent_id" - the id of the step this one branches from, or "root" for a\n'
        "                top-level step (the question itself is the root)\n"
        '  "kind"      - one of: observation, thought, option, decision, conclusion\n'
        '  "text"      - the step, one concise sentence (max ~30 words)\n'
        "Order the array so a parent always appears before its children. Branch into\n"
        '"option" steps where the reasoning forks, make a "decision" among them, and end\n'
        'each branch with a "conclusion".\n'
        'Example: [{"id":"s1","parent_id":"root","kind":"observation","text":"..."},\n'
        '          {"id":"s2","parent_id":"s1","kind":"option","text":"..."}]\n'
        "JSON:"
    )
    # The pack owns the framing; {input} is where the task body lands (mirrors mindmap).
    if "{input}" in pack.prompt_template:
        return pack.prompt_template.replace("{input}", body)
    return f"{pack.prompt_template}\n\n{body}"


def _extract_json_array(text: str) -> list[Any]:
    """Tolerate prose, code fences, etc. around the JSON array."""
    fenced = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\[.*\]", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _finalize_leaves(nodes: list[ThoughtNode]) -> list[ThoughtNode]:
    """Mark childless nodes (and conclusions) as terminal — they are the tree's tips."""
    parents = {n.parent_id for n in nodes if n.parent_id is not None}
    out: list[ThoughtNode] = []
    for n in nodes:
        is_leaf = n.id not in parents or n.kind == "conclusion"
        out.append(dataclasses.replace(n, status="final") if is_leaf and n.kind != ROOT_KIND
                   else n)
    return out


def _assemble(
    question: str,
    raw_steps: list[Any],
    *,
    thresholds: dict[str, Any],
    required_fields: tuple[str, ...],
) -> list[ThoughtNode]:
    """Build a valid decision tree from raw model steps, capped by the pack thresholds.

    A step whose parent is unknown is reattached to the root, so the result is always a
    single connected tree that grows downward — never a forest or a dangling node.
    """
    root = ThoughtNode(id="root", text=question[:280], kind=ROOT_KIND,
                       parent_id=None, depth=0)
    by_id: dict[str, ThoughtNode] = {"root": root}
    order: list[str] = ["root"]
    children: dict[str, int] = {"root": 0}

    for raw in raw_steps:
        step = clean_step(raw, required_fields=required_fields)
        if step is None:
            continue
        nid = step["id"] or f"s{len(order)}"
        if nid in by_id:
            nid = f"{nid}-{len(order)}"
        parent_id = step["parent_id"] if step["parent_id"] in by_id else "root"
        depth = by_id[parent_id].depth + 1
        if not within_limits(depth, children.get(parent_id, 0), len(order), thresholds):
            continue
        node = ThoughtNode(id=nid, text=step["text"], kind=step["kind"],
                           parent_id=parent_id, depth=depth)
        by_id[nid] = node
        order.append(nid)
        children[parent_id] = children.get(parent_id, 0) + 1
        children.setdefault(nid, 0)

    return _finalize_leaves([by_id[i] for i in order])


def _offline_tree(question: str, thresholds: dict[str, Any]) -> list[ThoughtNode]:
    """Deterministic, model-free decision tree so the page always animates downward.

    Generic by construction — no domain strings — it lays out the universal shape of a
    decision: frame the question, weigh two paths, decide, conclude.
    """
    steps: list[dict[str, Any]] = [
        {"id": "obs", "parent_id": "root", "kind": "observation",
         "text": "Identify what the question is really asking and the constraints."},
        {"id": "a", "parent_id": "obs", "kind": "option",
         "text": "Path A: the straightforward approach."},
        {"id": "a1", "parent_id": "a", "kind": "thought",
         "text": "If A, weigh its cost, speed, and certainty."},
        {"id": "b", "parent_id": "obs", "kind": "option",
         "text": "Path B: the alternative approach."},
        {"id": "b1", "parent_id": "b", "kind": "thought",
         "text": "If B, weigh its cost, speed, and certainty."},
        {"id": "dec", "parent_id": "obs", "kind": "decision",
         "text": "Choose the path with the better value under the constraints."},
        {"id": "con", "parent_id": "dec", "kind": "conclusion",
         "text": "Proceed with the chosen path and validate the outcome."},
    ]
    return _assemble(question, steps, thresholds=thresholds,
                     required_fields=("id", "text", "kind"))


def _pick_conclusion(nodes: list[ThoughtNode]) -> str:
    """The trace's headline answer: the deepest conclusion, else the deepest leaf."""
    conclusions = [n for n in nodes if n.kind == "conclusion"]
    pool = conclusions or [n for n in nodes if n.status == "final"]
    if not pool:
        return ""
    return max(pool, key=lambda n: n.depth).text


def _child_counts(nodes: list[ThoughtNode]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for n in nodes:
        counts.setdefault(n.id, 0)
        if n.parent_id is not None:
            counts[n.parent_id] = counts.get(n.parent_id, 0) + 1
    return counts


def _pick_branch_point(nodes: list[ThoughtNode]) -> str:
    """Where a continuation attaches by default: the deepest conclusion/leaf."""
    if not nodes:
        return "root"
    conclusions = [n for n in nodes if n.kind == "conclusion"]
    pool = conclusions or [n for n in nodes if n.status == "final"] or list(nodes)
    return max(pool, key=lambda n: n.depth).id


def _finalize_new(new_nodes: list[ThoughtNode],
                  by_id: dict[str, ThoughtNode]) -> list[ThoughtNode]:
    """Mark the new childless nodes (and conclusions) terminal, across the WHOLE tree."""
    parents = {n.parent_id for n in by_id.values() if n.parent_id is not None}
    out: list[ThoughtNode] = []
    for n in new_nodes:
        is_leaf = n.id not in parents or n.kind == "conclusion"
        out.append(dataclasses.replace(n, status="final")
                   if is_leaf and n.kind != ROOT_KIND else n)
    return out


def _render_tree(nodes: list[ThoughtNode]) -> str:
    return "\n".join(
        f'- {n.id} ({n.kind}, parent={n.parent_id or "-"}): {n.text}' for n in nodes
    ) or "- (empty)"


def _extend(
    existing: list[ThoughtNode],
    raw_steps: list[Any],
    *,
    from_id: str,
    thresholds: dict[str, Any],
    required_fields: tuple[str, ...],
) -> list[ThoughtNode]:
    """Attach NEW steps onto an existing tree and return ONLY the new nodes.

    New steps may reference any existing node id as their parent; an unknown parent
    reattaches to ``from_id`` (the chosen branch point), so continuations always graft
    onto the live tree rather than starting a new one. The pack's ``max_nodes`` caps the
    whole tree (existing + new) so repeated steering stays bounded.
    """
    by_id: dict[str, ThoughtNode] = {n.id: n for n in existing}
    if from_id not in by_id:
        from_id = _pick_branch_point(existing)
    children = _child_counts(existing)
    total = len(existing)
    new_nodes: list[ThoughtNode] = []

    for raw in raw_steps:
        step = clean_step(raw, required_fields=required_fields)
        if step is None:
            continue
        nid = step["id"] or f"c{total}"
        while nid in by_id:
            nid = f"{nid}-{total}"
        parent_id = step["parent_id"] if step["parent_id"] in by_id else from_id
        depth = by_id[parent_id].depth + 1
        if not within_limits(depth, children.get(parent_id, 0), total, thresholds):
            continue
        node = ThoughtNode(id=nid, text=step["text"], kind=step["kind"],
                           parent_id=parent_id, depth=depth)
        by_id[nid] = node
        children[parent_id] = children.get(parent_id, 0) + 1
        children.setdefault(nid, 0)
        new_nodes.append(node)
        total += 1

    return _finalize_new(new_nodes, by_id)


def _offline_continuation(steer: str, from_id: str) -> list[dict[str, Any]]:
    """Deterministic model-free continuation so steering always advances the tree."""
    label = steer.strip() or "the most promising branch"
    return [
        {"id": "c_obs", "parent_id": from_id, "kind": "observation",
         "text": f"Focus the next step on {label}."},
        {"id": "c_opt", "parent_id": "c_obs", "kind": "option",
         "text": "A refined path that addresses the steer."},
        {"id": "c_dec", "parent_id": "c_obs", "kind": "decision",
         "text": "Commit to the refined path."},
        {"id": "c_con", "parent_id": "c_dec", "kind": "conclusion",
         "text": f"Next: act on {label} and validate the result."},
    ]


def _build_continue_prompt(question: str, existing: list[ThoughtNode], steer: str,
                           from_id: str, pack: Pack) -> str:
    steer_line = steer.strip() or (
        "(no steer given — extend the most promising branch toward a firmer conclusion)")
    body = (
        f"ORIGINAL QUESTION:\n{question}\n\n"
        f"EXISTING REASONING TREE (id (kind, parent): text):\n{_render_tree(existing)}\n\n"
        f"STEER — continue the reasoning in THIS direction:\n{steer_line}\n\n"
        "Add NEW steps that EXTEND the tree (never repeat an existing step). Each new step\n"
        'must branch from an EXISTING node id via "parent_id" — prefer branching from '
        f'"{from_id}".\n'
        "Same JSON array format: objects with id, parent_id, kind "
        "(observation|thought|option|decision|conclusion), text.\n"
        "End the new branch with a conclusion. JSON:"
    )
    if "{input}" in pack.prompt_template:
        return pack.prompt_template.replace("{input}", body)
    return f"{pack.prompt_template}\n\n{body}"


def continue_reasoning(
    question: str,
    existing_nodes: list[ThoughtNode],
    steer: str,
    *,
    pack: Pack,
    trace_id: str,
    from_id: Optional[str] = None,
    generate: Optional[Generate] = None,
    provider: str = "echo",
    model: str = "stub-local",
    created_at: str = "",
) -> ThoughtTrace:
    """Extend an existing tree with a steered continuation; nodes = the NEW nodes only.

    The returned trace carries just the new nodes (each linking to an existing parent id)
    so the caller appends them to the live tree. Same gate sandwich as ``reason``.
    """
    thresholds = dict(pack.thresholds)
    required = pack.required_output_fields or ("id", "text", "kind")
    branch = from_id if (from_id and any(n.id == from_id for n in existing_nodes)) \
        else _pick_branch_point(existing_nodes)

    gate = pre_gate(steer.strip() or question, thresholds)
    if not gate.passed:
        return ThoughtTrace(id=trace_id, question=steer or question, nodes=(),
                            provider=provider, model=model, source="blocked",
                            conclusion=f"(blocked: {gate.reason})", created_at=created_at)

    new_nodes: list[ThoughtNode] = []
    source = "offline"
    if generate is not None:
        try:
            completion = generate(
                _build_continue_prompt(question, existing_nodes, steer, branch, pack))
            parsed = _extract_json_array(completion)
            assembled = _extend(existing_nodes, parsed, from_id=branch,
                                thresholds=thresholds, required_fields=required)
            if assembled:
                new_nodes, source = assembled, "model"
        except ModelError:
            pass
        except Exception:
            pass

    if not new_nodes:
        new_nodes = _extend(existing_nodes, _offline_continuation(steer, branch),
                            from_id=branch, thresholds=thresholds,
                            required_fields=("id", "text", "kind"))

    return ThoughtTrace(
        id=trace_id, question=steer or question, nodes=tuple(new_nodes),
        provider=provider, model=model, source=source,
        conclusion=_pick_conclusion(new_nodes), created_at=created_at,
    )


def _clean_suggestions(parsed: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        text = item.get("text") if isinstance(item, dict) else item
        text = " ".join(str(text or "").split()).strip()[:70]
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def _offline_suggestions(existing: list[ThoughtNode]) -> list[str]:
    """Deterministic next-step pills so the steer panel always has options."""
    has_options = any(n.kind == "option" for n in existing)
    base = [
        "Weigh the options against each other" if has_options
        else "Break the problem into options",
        "Surface the biggest risk and test it",
        "Define what success looks like",
    ]
    return base[:3]


def suggest_next_steps(
    question: str,
    existing_nodes: list[ThoughtNode],
    *,
    pack: Pack,
    generate: Optional[Generate] = None,
    k: int = 3,
) -> list[str]:
    """Propose up to ``k`` short next-step steers, grounded in the tree so far.

    Falls back to deterministic pills when no model is reachable or output is unusable,
    so the UI always has something to offer.
    """
    if generate is not None:
        prompt = (
            f"ORIGINAL QUESTION:\n{question}\n\n"
            f"REASONING SO FAR:\n{_render_tree(existing_nodes)}\n\n"
            f"Propose exactly {k} short next-step directions the reasoning could take from "
            "here (a deeper branch, a risk to test, an alternative to weigh). Each is an "
            "imperative phrase of at most 8 words.\n"
            'Reply with ONLY a JSON array of strings. '
            'Example: ["Weigh cost of each option","Surface the biggest risk"]\nJSON:'
        )
        try:
            cleaned = _clean_suggestions(_extract_json_array(generate(prompt)))
            if cleaned:
                return cleaned[:k]
        except ModelError:
            pass
        except Exception:
            pass
    return _offline_suggestions(existing_nodes)[:k]


def reason(
    question: str,
    *,
    pack: Pack,
    trace_id: str,
    generate: Optional[Generate] = None,
    provider: str = "echo",
    model: str = "stub-local",
    created_at: str = "",
) -> ThoughtTrace:
    """Run one chain-of-thought and return the assembled decision tree.

    Honors the gate sandwich: ``pre_gate`` may refuse to call the model at all, and every
    emitted step passes the post-gate (``clean_step`` + ``within_limits``) before it can
    join the tree.
    """
    question = (question or "").strip()
    thresholds = dict(pack.thresholds)
    required = pack.required_output_fields or ("id", "text", "kind")

    gate = pre_gate(question, thresholds)
    if not gate.passed:
        root = ThoughtNode(id="root", text=question[:280] or "(empty)", kind=ROOT_KIND,
                           status="final")
        return ThoughtTrace(id=trace_id, question=question, nodes=(root,),
                            provider=provider, model=model, source="blocked",
                            conclusion=f"(blocked: {gate.reason})", created_at=created_at)

    nodes: list[ThoughtNode] = []
    source = "offline"
    if generate is not None:
        try:
            completion = generate(_build_prompt(question, pack))
            parsed = _extract_json_array(completion)
            assembled = _assemble(question, parsed, thresholds=thresholds,
                                  required_fields=required)
            # >1 means the model produced at least one real step beyond the root.
            if len(assembled) > 1:
                nodes, source = assembled, "model"
        except ModelError:
            pass
        except Exception:
            pass

    if not nodes:
        nodes = _offline_tree(question, thresholds)

    return ThoughtTrace(
        id=trace_id, question=question, nodes=tuple(nodes), provider=provider,
        model=model, source=source, conclusion=_pick_conclusion(nodes),
        created_at=created_at,
    )
