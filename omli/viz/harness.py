"""RunHarness — drive the REAL OMLi stack over ingested inputs and capture its events.

What is real here (not mocked):
  * ModelRegistry + Router (model resolved by id; HARD CONSTRAINT #1)
  * Agent with the real PreGate / PostGate sandwich and bounded escalation
  * ArtifactStore append-only successors with linked provenance + ModelRef stamps
  * EventBus emissions (pre_gate, model_call, post_gate, escalated, blocked_*, wrote)

What is stubbed (legitimately, via the provider/adapter seam — same as EchoProvider):
  * the model's text. `ScriptedEchoProvider` returns a JSON candidate whose confidence
    is a deterministic function of the input, so the *real* gates and escalation logic
    fire on real content. Successors are written to an IN-MEMORY store so the durable
    var/artifacts.jsonl is never mutated by an observation run.

This is an observation harness, not a core orchestrator: it lives outside omli/core and
omli/agents, and it only walks the fixed chain that the architecture already defines.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from omli.agents.base import Agent
from omli.artifacts import ArtifactStore
from omli.artifacts.schema import ARTIFACT_KINDS
from omli.events.bus import Event, EventBus
from omli.models.provider import ModelProvider, ModelRequest, ModelResponse
from omli.models.registry import ModelEntry, parse_registry
from omli.packs.schema import Escalation, ModelSelection, Pack

# The chain steps a package walks (everything after the root CanonicalInput).
STEP_KINDS = ("Spec", "DecisionRecord", "WorkResult", "OutcomeRecord")
# Station index by produced kind — matches the warehouse floor (Specifier..Finisher).
STATION_OF = {k: i for i, k in enumerate(STEP_KINDS)}

DEFAULT_STORE = "var/artifacts.jsonl"

# Events the GUI animates. artifact_written is the store's echo of `wrote`, dropped as noise.
_DROP = {"artifact_written"}
_SEV = {
    "wrote": "good", "shipped": "good", "post_gate": "",
    "escalated": "warn",
    "blocked_post": "bad", "blocked_pre": "bad", "model_error": "bad", "rejected": "bad",
    "gov_finding": "gov", "canonical_in": "",
}


# --------------------------------------------------------------------------- #
# The only stub: a deterministic model behind the real adapter seam.
# --------------------------------------------------------------------------- #
class ScriptedEchoProvider(ModelProvider):
    """Offline adapter that returns a JSON candidate with a deterministic confidence.

    Real gates read this confidence (via parse_signals), so escalation/blocks are decided
    by genuine OMLi logic — not faked. The escalation model scores higher, so a bounced
    package usually (not always) clears on retry, exactly like a real bigger-model hand-off.
    """

    key = "scripted-echo"

    def invoke(self, entry: ModelEntry, request: ModelRequest) -> ModelResponse:
        user = ""
        for m in reversed(request.messages):
            if m.role == "user":
                user = m.content
                break
        h = int(hashlib.sha256((entry.model_id + "|" + user).encode("utf-8")).hexdigest(), 16)
        r = (h % 1000) / 1000.0
        if "burst" in entry.model_id or "xl" in entry.model_id:
            conf = round(0.70 + r * 0.27, 2)      # escalation brain: mostly clears
        else:
            conf = round(0.30 + r * 0.55, 2)      # base brain: ~half dip below thresholds
        text = json.dumps({
            "text": f"[{entry.model_id}] " + " ".join(user.split())[:90],
            "confidence": conf,
        })
        # rough token estimate (~3/4 word) so the Mind can show usage; a real adapter
        # returns true prompt/completion token counts here.
        in_tok = int(len(user.split()) * 1.3) + 8
        out_tok = int(len(text.split()) * 1.3)
        return ModelResponse(text=text, served_model_id=entry.model_id,
                             input_tokens=in_tok, output_tokens=out_tok)


def _registry_dict() -> Dict[str, Any]:
    caps = {
        "context_window": 32768, "max_output_tokens": 8192,
        "native_tool_calling": True, "parallel_tool_calls": True,
        "structured_output": "json_mode", "thinking_mode": True, "vision": False,
    }
    return {
        "metadata": {
            "registry_id": "viz_sim_registry", "registry_version": "1.0.0",
            "authored_at": "2026-06-24T00:00:00Z", "authored_by": "viz@local",
            # `staging`, not `draft`: the TTMC S8 gate admits only production/staging, and
            # these sims exist to BE run by the control room. Matches the sibling fixture
            # registry in omli/emergence/harness.py, which is staging at this level too.
            "status": "staging", "description": "Offline simulation registry for the control room.",
        },
        "models": [
            {
                "model_id": "qwen3-4b-sim", "display_name": "Qwen3 4B (sim)", "family": "qwen3",
                "provider_kind": "openai-compatible", "adapter": "scripted-echo",
                "endpoint": "sim://local", "pin": {"ref": "sim-base-2026-06", "quant": None},
                "reproducible": False, "status": "staging", "capabilities": caps,
                "params_default": {"temperature": 0.2},
            },
            {
                "model_id": "glm-burst-sim", "display_name": "GLM burst (sim)", "family": "glm-5",
                "provider_kind": "openai-compatible", "adapter": "scripted-echo",
                "endpoint": "sim://burst", "pin": {"ref": "sim-burst-2026-06", "quant": None},
                "reproducible": False, "status": "staging", "capabilities": caps,
                "params_default": {"temperature": 0.3},
            },
        ],
    }


def _packs() -> Dict[str, Pack]:
    """One pack per chain step. Real thresholds + escalation drive real gate behavior."""
    base, burst = "qwen3-4b-sim", "glm-burst-sim"

    def pk(name, identity, threshold, escalation=None):
        return Pack(
            name=name, version="0.1.0", identity=identity,
            prompt_template="Advance this artifact:\n{input}",
            required_output_fields=("text",),
            thresholds={"min_confidence": threshold},
            model_selection=ModelSelection(model_id=base, escalation=escalation),
        )

    return {
        "Spec": pk("specifier", "Turns a canonical input into a spec.", 0.45),
        "DecisionRecord": pk("decider", "Selects a route for the spec.", 0.62,
                             Escalation(model_id=burst, trigger="low_confidence", max_escalations=1)),
        "WorkResult": pk("worker", "Performs the decided work.", 0.60,
                        Escalation(model_id=burst, trigger="gate_rejection", max_escalations=1)),
        "OutcomeRecord": pk("finisher", "Finalizes the outcome.", 0.50),
    }


class RunHarness:
    """Builds the real stack and yields enriched events as packages walk the chain."""

    def __init__(self, store_path: str | Path = DEFAULT_STORE) -> None:
        self._store_path = Path(store_path)
        self._registry = parse_registry(_registry_dict())
        self._packs = _packs()
        self._providers = {"scripted-echo": ScriptedEchoProvider()}
        self._collected: List[Dict[str, Any]] = []
        self._cur: Dict[str, Any] = {"trace": None, "station": -1, "project": None}

    # -- the read-only inputs (durable store is never written) ----------------
    def inputs(self) -> List:
        store = ArtifactStore.from_log(self._store_path)
        return list(store.by_kind("CanonicalInput"))

    def persisted(self) -> List[Dict[str, Any]]:
        store = ArtifactStore.from_log(self._store_path)
        return [a.to_dict() for a in store.all()]

    # -- run + capture --------------------------------------------------------
    def _on_event(self, e: Event) -> None:
        if e.name in _DROP:
            return
        payload = dict(e.payload)
        self._collected.append({
            "i": len(self._collected),
            "name": e.name,
            "trace": self._cur["trace"],
            "station": self._cur["station"],
            "project": self._cur["project"],
            "kind": payload.get("kind"),
            "model": payload.get("model") or payload.get("to_model"),
            "sev": _SEV.get(e.name, ""),
            "payload": payload,
        })

    def _push(self, name: str, **payload) -> None:
        """Append a harness-level marker event (canonical_in / shipped) directly."""
        self._collected.append({
            "i": len(self._collected), "name": name,
            "trace": self._cur["trace"], "station": self._cur["station"],
            "project": self._cur["project"], "kind": payload.get("kind"),
            "model": None, "sev": _SEV.get(name, ""), "payload": payload,
        })

    @staticmethod
    def _project_of(ci: Any) -> str:
        return ci.payload.get("project", ci.id[:8])

    @staticmethod
    def _readable(art: Any) -> Dict[str, Any]:
        """A compact, human-readable snapshot of an artifact for the context reader.

        This is "what's actually in there": the text the brain produced, its confidence,
        which agent/pack/model made it, and the provenance link back to its predecessor —
        so clicking a document in the library opens its real contents, not just a label.
        """
        d = art.to_dict()
        payload = d.get("payload", {}) or {}
        prov = d.get("provenance", {}) or {}
        mref = prov.get("model_ref") or {}
        pack = " ".join(x for x in (prov.get("pack_name"), prov.get("pack_version")) if x)
        return {
            "id": d.get("id"),
            "kind": d.get("kind"),
            "created_at": d.get("created_at"),
            "text": payload.get("text") or payload.get("input") or "",
            "confidence": payload.get("confidence"),
            "agent": prov.get("agent"),
            "pack": pack,
            "model": mref.get("served_model_id") or mref.get("model_id"),
            "predecessor_ids": prov.get("predecessor_ids", []),
            "payload": payload,
        }

    def _attach_content(self, run_store: ArtifactStore, inputs: List[Any]) -> None:
        """Enrich every collected event that names an artifact with its readable content.

        Produced successors live in ``run_store``; the root CanonicalInputs come from the
        durable store (``inputs``). Best-effort — an event whose artifact can't be resolved
        is simply left without content and the reader falls back to its label.
        """
        by_id: Dict[str, Any] = {a.id: a for a in run_store.all()}
        for ci in inputs:
            by_id.setdefault(ci.id, ci)
        for e in self._collected:
            aid = (e.get("payload") or {}).get("artifact")
            art = by_id.get(aid) if aid else None
            if art is not None:
                e["content"] = self._readable(art)

    def compute_events(
        self,
        limit: Optional[int] = None,
        project: Optional[str] = None,
        rank: Optional[Dict[str, float]] = None,
    ) -> List[Dict[str, Any]]:
        """Walk ingested CanonicalInputs through the real chain; return the event script.

        ``project`` scopes the run to a single project's inputs (the GUI "Go" with a
        project selected). ``rank`` is a ``{project: score}`` map (higher = sooner) used
        to order the inputs by recency + priority when no project is selected — the
        autonomous "nonstop" mode. Neither changes what the chain *does*; they only pick
        and order which real inputs it walks.
        """
        self._collected = []
        bus = EventBus()
        bus.subscribe(self._on_event)
        run_store = ArtifactStore(path=None, bus=bus)  # in-memory: durable log untouched

        agents = {
            kind: Agent(self._packs[kind], self._registry, self._providers, run_store, bus=bus)
            for kind in STEP_KINDS
        }

        inputs = self.inputs()
        if project:
            inputs = [ci for ci in inputs if self._project_of(ci) == project]
        if rank:
            inputs = sorted(
                inputs,
                key=lambda ci: rank.get(self._project_of(ci), float("-inf")),
                reverse=True,
            )
        if limit is not None:
            inputs = inputs[:limit]

        for ci in inputs:
            project = ci.payload.get("project", ci.id[:8])
            self._cur = {"trace": ci.id, "station": -1, "project": project}
            self._push("canonical_in", artifact=ci.id, kind="CanonicalInput", project=project)

            current = ci
            for kind in STEP_KINDS:
                self._cur = {"trace": ci.id, "station": STATION_OF[kind], "project": project}
                out = agents[kind].run(current, kind)
                if out is None:
                    break  # gated out — a blocked_* event was already captured
                current = out

            if current.kind == "OutcomeRecord":
                self._cur = {"trace": ci.id, "station": len(STEP_KINDS), "project": project}
                self._push("shipped", artifact=current.id, kind="OutcomeRecord", project=project)

        self._attach_content(run_store, inputs)
        return self._collected

    def summary(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        def n(name): return sum(1 for e in events if e["name"] == name)
        s = {
            "inputs": n("canonical_in"), "shipped": n("shipped"),
            "escalated": n("escalated"),
            "blocked": n("blocked_post") + n("blocked_pre") + n("model_error"),
            "wrote": n("wrote"), "events": len(events),
        }
        s["narrative"] = self.narrate(events, s)
        return s

    # Plain-English stage names, for a summary a human can read at a glance.
    _STAGE_LABEL = {
        "Spec": "writing the spec",
        "DecisionRecord": "choosing a route",
        "WorkResult": "doing the work",
        "OutcomeRecord": "finalizing the outcome",
    }
    _BLOCK_NAMES = {"blocked_post", "blocked_pre", "model_error", "rejected"}

    def narrate(self, events: List[Dict[str, Any]],
                totals: Optional[Dict[str, Any]] = None) -> str:
        """Turn the raw event script into a short plain-English run report."""
        t = totals or self.summary(events)
        # group events by project, preserving first-seen order
        order: List[str] = []
        by_proj: Dict[str, List[Dict[str, Any]]] = {}
        for e in events:
            p = e.get("project") or "(unknown)"
            if p not in by_proj:
                by_proj[p] = []
                order.append(p)
            by_proj[p].append(e)

        lines: List[str] = []
        n_proj = len(order)
        head = f"OMLi walked {n_proj} project{'s' if n_proj != 1 else ''} through the chain."
        lines.append(head)
        bits = []
        if t["shipped"]:
            bits.append(f"{t['shipped']} shipped a finished result")
        if t["escalated"]:
            bits.append(f"{t['escalated']} needed a stronger model partway through")
        if t["blocked"]:
            bits.append(f"{t['blocked']} were stopped by a quality gate")
        if bits:
            lines.append("In short: " + "; ".join(bits) + ".")
        lines.append("")
        lines.append("By project:")
        for p in order:
            evs = by_proj[p]
            esc = sum(1 for e in evs if e["name"] == "escalated")
            blocked = next((e for e in evs if e["name"] in self._BLOCK_NAMES), None)
            shipped = any(e["name"] == "shipped" for e in evs)
            esc_note = ""
            if esc:
                esc_note = (f" (after escalating to a stronger model"
                            f"{' once' if esc == 1 else f' {esc} times'})")
            if shipped:
                lines.append(f"• {p} — shipped a finished result{esc_note}.")
            elif blocked:
                stage = self._STAGE_LABEL.get(blocked.get("kind"))
                where = f"while {stage}" if stage else "early in the chain"
                lines.append(f"• {p} — stopped {where}; a gate judged the output "
                             f"below the confidence bar{esc_note}.")
            else:
                lines.append(f"• {p} — did not finish the chain{esc_note}.")
        return "\n".join(lines)


def build_default_harness() -> RunHarness:
    return RunHarness()
