"""Run an Up-Next task with the Claude Agent SDK and stream live build metrics.

``run_stream`` drives one headless Claude run (via ``claude_agent_sdk.query``) in a
project's working directory and yields JSON-safe events as it executes: assistant
text, tool-use markers, rolling token metrics (tokens in/out + cache, context-%,
distribution), and a terminal result (cost, turns, session id). The server forwards
these over SSE so the floor's run dashboard updates live.

Telemetry comes from each ``AssistantMessage.usage`` and the final ``ResultMessage``
(input/output/cache token counts). Context-% is cumulative input ÷ the model's
context window (a small lookup, since the CLI/SDK don't expose the window directly).
Session continuation (``resume``) lets the Claude input box steer a run as a
follow-up turn. There is no mid-run pause anywhere — the pool pauses *between* tasks
and a run is stopped by cancelling the stream.

If the SDK import fails, ``run_stream`` falls back to ``claude -p`` (degraded: text +
end-of-run totals only).
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator, Optional

# Model context windows (tokens) for context-%, keyed by a substring of the model id.
_MODEL_WINDOW = [("[1m]", 1_000_000), ("1m", 1_000_000),
                 ("opus", 200_000), ("sonnet", 200_000), ("haiku", 200_000)]
_DEFAULT_WINDOW = 200_000


def context_window(model: str) -> int:
    m = (model or "").lower()
    for key, win in _MODEL_WINDOW:
        if key in m:
            return win
    return _DEFAULT_WINDOW


def _u(usage: Any, field: str) -> int:
    """Read a token field from a usage object/dict; 0 if absent."""
    if usage is None:
        return 0
    if isinstance(usage, dict):
        v = usage.get(field, 0)
    else:
        v = getattr(usage, field, 0)
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _metrics(usage: Any, model: str, out_total: int, started: float,
             turns: int) -> dict[str, Any]:
    fresh = _u(usage, "input_tokens")
    cache_read = _u(usage, "cache_read_input_tokens")
    cache_creation = _u(usage, "cache_creation_input_tokens")
    ctx = fresh + cache_read + cache_creation          # everything currently in context
    win = context_window(model)
    return {
        "type": "metrics",
        "in": ctx, "out": out_total,
        "fresh_input": fresh, "cache_read": cache_read, "cache_creation": cache_creation,
        "window": win,
        "context_pct": round(min(100.0, 100.0 * ctx / win), 1) if win else 0.0,
        "distribution": {"fresh_input": fresh, "cache_read": cache_read,
                         "cache_creation": cache_creation, "output": out_total},
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "turns": turns,
    }


async def run_stream(prompt: str, cwd: Path, *, model: Optional[str] = None,
                     resume: Optional[str] = None,
                     permission_mode: str = "acceptEdits") -> AsyncIterator[dict[str, Any]]:
    """Yield live events while a Claude run executes `prompt` in `cwd`.

    Event types: start, text, tool, metrics, done, error. All dicts are JSON-safe.
    """
    started = time.monotonic()
    try:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                      ResultMessage, SystemMessage, TextBlock,
                                      ToolUseBlock, query)
    except ImportError:  # SDK missing → degraded CLI fallback
        async for ev in _cli_fallback(prompt, cwd, model, started):
            yield ev
        return

    # Use the Claude Code / claude.ai login, not a stray pay-as-you-go key. The SDK
    # spawns the `claude` CLI which inherits this process's env, so a per-call
    # options.env is not enough — the key must be removed from os.environ itself.
    import os as _os
    for _k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        _os.environ.pop(_k, None)
    opts = ClaudeAgentOptions(cwd=str(cwd), permission_mode=permission_mode,
                              model=model, resume=resume)
    out_total = 0
    last_model = model or ""
    turns = 0
    try:
        async for msg in query(prompt=prompt, options=opts):
            if isinstance(msg, SystemMessage):
                if getattr(msg, "subtype", "") == "init":
                    data = getattr(msg, "data", {}) or {}
                    last_model = data.get("model") or last_model
                    yield {"type": "start", "session_id": data.get("session_id"),
                           "model": last_model, "cwd": str(cwd)}
            elif isinstance(msg, AssistantMessage):
                turns += 1
                last_model = getattr(msg, "model", "") or last_model
                for block in (getattr(msg, "content", None) or []):
                    if isinstance(block, TextBlock) and block.text.strip():
                        yield {"type": "text", "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        prev = json.dumps(getattr(block, "input", {}), default=str)[:160]
                        yield {"type": "tool", "name": getattr(block, "name", "tool"),
                               "input_preview": prev}
                out_total += _u(getattr(msg, "usage", None), "output_tokens")
                yield _metrics(getattr(msg, "usage", None), last_model, out_total,
                               started, turns)
            elif isinstance(msg, ResultMessage):
                yield {"type": "done",
                       "session_id": getattr(msg, "session_id", None),
                       "cost_usd": getattr(msg, "total_cost_usd", 0) or 0,
                       "turns": getattr(msg, "num_turns", turns),
                       "in": _u(getattr(msg, "usage", None), "input_tokens"),
                       "out": out_total,
                       "is_error": bool(getattr(msg, "is_error", False)),
                       "result": (getattr(msg, "result", "") or "")[:2000],
                       "elapsed_ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:
        yield {"type": "error", "message": f"{type(exc).__name__}: {exc}"}


async def _cli_fallback(prompt: str, cwd: Path, model: Optional[str],
                        started: float) -> AsyncIterator[dict[str, Any]]:
    """Degraded path when the SDK isn't importable: one `claude -p`, totals at the end."""
    yield {"type": "start", "session_id": None, "model": model or "claude", "cwd": str(cwd)}
    from omli.viz.claude_cli import subscription_env
    argv = ["claude", "-p", prompt, "--output-format", "json"]
    if model:
        argv += ["--model", model]
    try:
        # Subscription login only — the API-key env is stripped so this never meters.
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=900,
                              env=subscription_env())
        data = json.loads(proc.stdout or "{}")
        usage = data.get("usage", {}) or {}
        yield {"type": "text", "text": str(data.get("result", "")).strip()}
        yield {"type": "done", "session_id": data.get("session_id"),
               "cost_usd": data.get("total_cost_usd", 0) or 0, "turns": data.get("num_turns", 1),
               "in": _u(usage, "input_tokens"), "out": _u(usage, "output_tokens"),
               "is_error": proc.returncode != 0,
               "elapsed_ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:
        yield {"type": "error", "message": f"claude CLI fallback failed: {exc}"}
