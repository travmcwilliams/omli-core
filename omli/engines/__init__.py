"""Coding-agent engines — one seam for every terminal agent OMLi can dedicate work to.

The hub already drives headless Claude (`omli.viz.claude_cli`). This package generalizes
that seam to every agentic CLI the owner holds a *subscription* login for — today Claude
(claude.ai login), Codex (ChatGPT login) and Grok (grok.com / X login) — so a roadmap
sprint can be dedicated to any of them interchangeably.

Registry-driven (Primitive 1): each engine is a data row in `omli.engines.spec.ENGINES`
(binary, argv shape, autonomy flags, metered-key env vars); nothing else names an engine.
Subscription-only (the M2 guard, extended): every spawn goes through
:func:`omli.engines.run.subscription_env`, which strips ALL metered API keys so an engine
can only authenticate with its interactive subscription login — never pay-as-you-go.
"""

from __future__ import annotations

from omli.engines.run import EngineResult, run_engine, run_headless_turn, subscription_env
from omli.engines.spec import AUTONOMY_LEVELS, ENGINES, EngineSpec, build_argv

__all__ = [
    "AUTONOMY_LEVELS",
    "ENGINES",
    "EngineResult",
    "EngineSpec",
    "build_argv",
    "run_engine",
    "run_headless_turn",
    "subscription_env",
]
