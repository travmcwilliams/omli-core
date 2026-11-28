"""Which model OMLi chooses to guide the interview + synthesis, and how to call it.

Governed by data: ``packs/project-intake/pack.yaml`` declares the local model and
the escalation target (mirroring the Router's model_selection contract). At runtime
``choose_model`` decides whether a goal is hard enough to escalate, and ``get_generate``
returns the matching callable — local Ollama via the existing seam, or the Claude CLI.
Every caller treats the result as best-effort: failures fall back to templates.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from omli.models.errors import ModelError, ModelUnavailable
from omli.models.ollama import OllamaModel

Generate = Callable[[str], str]

_REPO = Path(__file__).resolve().parents[2]
_PACK = _REPO / "packs" / "project-intake" / "pack.yaml"

# Defaults if the pack is missing/unreadable — kept aligned with the mind map's seam.
_DEFAULT_LOCAL = "llama3.1:8b"
_DEFAULT_ESCALATION = "claude"

# Types whose goals tend to need the stronger model, and ambiguity markers that push
# any project toward escalation.
_HARD_TYPES = {"agent", "infra", "data-ml", "research"}
_AMBIGUITY = ("not sure", "unsure", "tbd", "figure out", "explore", "research", "complex",
              "multi-agent", "orchestrat", "autonomous")


@dataclass(frozen=True)
class ModelChoice:
    model_id: str
    adapter: str          # "ollama" | "claude-cli"
    escalated: bool
    reason: str
    available: bool


def _pack() -> dict[str, Any]:
    if not _PACK.exists():
        return {}
    try:
        return yaml.safe_load(_PACK.read_text(encoding="utf-8")) or {}
    except (ValueError, OSError):
        return {}


def _declared() -> tuple[str, str]:
    sel = (_pack().get("model_selection") or {})
    local = str(sel.get("model_id") or _DEFAULT_LOCAL)
    esc = ((sel.get("escalation") or {}).get("model_id")) or _DEFAULT_ESCALATION
    return local, str(esc)


def _is_hard(base: dict[str, Any]) -> tuple[bool, str]:
    goal = str(base.get("goal", "")).lower()
    if str(base.get("type", "")) in _HARD_TYPES:
        return True, f"type '{base.get('type')}' benefits from the stronger model"
    if len(goal) > 220:
        return True, "goal is long/complex"
    hit = next((w for w in _AMBIGUITY if w in goal), None)
    if hit:
        return True, f"goal signals open-endedness ('{hit}')"
    return False, "goal is bounded — local model is sufficient"


def _ollama_available(model_id: str) -> bool:
    try:
        return OllamaModel(model=model_id, timeout_s=3.0).available()
    except ModelError:
        return False
    except Exception:
        return False


def _claude_available() -> bool:
    return shutil.which("claude") is not None


def choose_model(base: dict[str, Any]) -> ModelChoice:
    """Decide which model guides this project's intake, the governed OMLi way."""
    local, escalation = _declared()
    hard, why = _is_hard(base)
    if hard and _claude_available():
        return ModelChoice(escalation, "claude-cli", True, f"escalated: {why}",
                           available=True)
    if hard and not _claude_available():
        # Wanted to escalate but Claude CLI isn't here — fall back to local, say so.
        return ModelChoice(local, "ollama", False,
                           f"would escalate ({why}) but Claude CLI absent — using local",
                           available=_ollama_available(local))
    return ModelChoice(local, "ollama", False, why, available=_ollama_available(local))


def _claude_generate(prompt: str) -> str:
    from omli.viz.claude_cli import subscription_env
    claude = shutil.which("claude") or "claude"
    comspec = os.environ.get("COMSPEC", "cmd.exe") if sys.platform == "win32" else None
    # Deliver the prompt over STDIN, not as an argv element: long/multi-line prompts passed
    # through `cmd /c claude -p "<prompt>"` get mangled by cmd.exe quoting (newlines, quotes,
    # `=` runs) and reach Claude truncated — which makes it "answer" a half-empty prompt.
    argv = ([comspec, "/c", claude, "-p"] if comspec else [claude, "-p"])
    try:
        # Subscription login only — the API-key env is stripped so intake never meters.
        proc = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=240,
                              env=subscription_env())
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        raise ModelUnavailable(f"claude CLI failed: {exc}") from exc
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 and not out:
        raise ModelUnavailable((proc.stderr or "").strip() or f"claude exited {proc.returncode}")
    return out


def get_generate(choice: ModelChoice) -> Optional[Generate]:
    """A ``generate`` callable for the chosen model, or None if it isn't reachable.

    None tells callers to use their deterministic fallback rather than block.
    """
    if choice.adapter == "claude-cli":
        return _claude_generate if _claude_available() else None
    if choice.available:
        return OllamaModel(model=choice.model_id).generate
    return None
