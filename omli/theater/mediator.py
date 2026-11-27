"""The Mind — the active mediator that frames each round and renders the closing verdict.

The Mind is the third participant. It does not decide *whether* the negotiation is done
(the deterministic convergence gate does that — Primitive 2); it shapes *how* it proceeds:
at the top of each round it reads the goal and the history so far and emits a short framing
that steers what the two agents are asked. At convergence it writes a verdict summarizing
the outcome — which can seed the next negotiation's goal (Phase 3 lineage).

Every string the Mind speaks comes from its pack block (``system``, ``frame_template``,
``verdict_template``); this module supplies only the generic mechanics (Primitive 1).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence, Tuple

from omli.artifacts.provenance import ModelRef
from omli.models.provider import Message, ProviderTable
from omli.models.registry import ModelEntry
from omli.theater.speak import speak

_DEFAULT_FRAME = (
    "Shared goal:\n{goal}\n\nConversation so far:\n{history}\n\n"
    "As the mediator, give a brief framing (2-3 sentences) that moves the two parties "
    "toward agreement on the goal. Do not take a side; surface the crux."
)
_DEFAULT_VERDICT = (
    "Shared goal:\n{goal}\n\nFinal exchange:\n{history}\n\nMeasured agreement: {agreement}\n\n"
    "As the mediator, state the outcome in 2-3 sentences: what was agreed and what remains open."
)


def render_history(history: Sequence[Tuple[str, str]], *, limit: int = 6) -> str:
    """A compact transcript of the last ``limit`` turns for prompting."""
    recent = list(history)[-limit:]
    if not recent:
        return "(no turns yet)"
    return "\n".join(f"{speaker}: {text.strip()}" for speaker, text in recent if text.strip())


def _fill(template: str, **fields: Any) -> str:
    out = template
    for key, value in fields.items():
        out = out.replace("{" + key + "}", str(value))
    return out


@dataclass(frozen=True)
class Mediator:
    """A resolved Mind: its model entry plus the pack-supplied prompts."""

    entry: ModelEntry
    providers: ProviderTable
    registry_version: str
    system: str = ""
    frame_template: str = _DEFAULT_FRAME
    verdict_template: str = _DEFAULT_VERDICT

    @classmethod
    def from_block(
        cls,
        block: Mapping[str, Any],
        entry: ModelEntry,
        providers: ProviderTable,
        registry_version: str,
    ) -> "Mediator":
        return cls(
            entry=entry,
            providers=providers,
            registry_version=registry_version,
            system=str(block.get("system", "")),
            frame_template=str(block.get("frame_template", _DEFAULT_FRAME)),
            verdict_template=str(block.get("verdict_template", _DEFAULT_VERDICT)),
        )

    def frame(self, goal: str, history: Sequence[Tuple[str, str]]) -> Tuple[str, ModelRef]:
        """The Mind's opening framing for a round (its turn, stored in the Spec)."""
        prompt = _fill(self.frame_template, goal=goal, history=render_history(history))
        messages = (
            Message("system", self.system or "You are an impartial mediator."),
            Message("user", prompt),
        )
        response, ref = speak(
            self.entry, self.providers, messages, registry_version=self.registry_version
        )
        return response.text.strip(), ref

    def verdict(
        self,
        goal: str,
        history: Sequence[Tuple[str, str]],
        convergence: Mapping[str, Any],
    ) -> Tuple[str, ModelRef]:
        """The Mind's closing verdict (stored in the terminal OutcomeRecord)."""
        prompt = _fill(
            self.verdict_template,
            goal=goal,
            history=render_history(history),
            agreement=convergence.get("agreement", ""),
        )
        messages = (
            Message("system", self.system or "You are an impartial mediator."),
            Message("user", prompt),
        )
        response, ref = speak(
            self.entry, self.providers, messages, registry_version=self.registry_version
        )
        return response.text.strip(), ref
