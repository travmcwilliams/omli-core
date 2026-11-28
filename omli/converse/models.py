"""Immutable record of a completed cross-project conversation.

Mirrors omli.cot.models: frozen dataclasses with symmetric to_dict/from_dict so a
conversation round-trips through JSON storage and the HTTP layer unchanged. A record
captures the two projects, the shared goal, every turn's message, and the outcome —
so a run that today vanishes on reload can be reviewed later from the history panel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ConvMessage:
    """One turn in the conversation. Fields mirror the live SSE ``turn`` event 1:1."""

    turn: int
    round: int
    speaker: str
    to: str
    text: str
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "round": self.round,
            "speaker": self.speaker,
            "to": self.to,
            "text": self.text,
            "ok": self.ok,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConvMessage":
        return cls(
            turn=int(data.get("turn", 0)),
            round=int(data.get("round", 0)),
            speaker=str(data.get("speaker", "")),
            to=str(data.get("to", "")),
            text=str(data.get("text", "")),
            ok=bool(data.get("ok", True)),
        )


@dataclass(frozen=True)
class ConversationRecord:
    """A persisted conversation: the two projects, the goal, and the full transcript."""

    id: str
    project_a: str
    project_b: str
    goal: str
    rounds: int
    messages: tuple[ConvMessage, ...] = field(default_factory=tuple)
    outcome: str = ""                 # the final message text (closest thing to a conclusion)
    stopped_reason: str = "complete"  # "complete" | "error"
    provider: str = "grok-cli"
    model: str = "grok"
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_a": self.project_a,
            "project_b": self.project_b,
            "goal": self.goal,
            "rounds": self.rounds,
            "messages": [m.to_dict() for m in self.messages],
            "outcome": self.outcome,
            "stopped_reason": self.stopped_reason,
            "provider": self.provider,
            "model": self.model,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConversationRecord":
        return cls(
            id=str(data["id"]),
            project_a=str(data.get("project_a", "")),
            project_b=str(data.get("project_b", "")),
            goal=str(data.get("goal", "")),
            rounds=int(data.get("rounds", 0)),
            messages=tuple(ConvMessage.from_dict(m) for m in data.get("messages", [])),
            outcome=str(data.get("outcome", "")),
            stopped_reason=str(data.get("stopped_reason", "complete")),
            provider=str(data.get("provider", "grok-cli")),
            model=str(data.get("model", "grok")),
            created_at=str(data.get("created_at", "")),
        )
