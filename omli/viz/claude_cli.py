"""Headless Claude Code invocation — one shared, safe seam.

Both the `/api/claude` route and the Brain Cockpit (`omli.viz.cockpit`) need to run a
one-shot headless Claude (`claude -p <prompt>`) in a trusted directory and capture its
text. Keeping that in one place means the safety model is defined once:

* the cwd is a resolved, trusted `Path` (callers derive it from the registered project
  list, never a raw client string),
* the prompt is delivered over stdin — no shell interpolation, no cmd.exe newline
  truncation, no command-line length limit,
* a set `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` is stripped so the claude.ai /
  Claude Code login is used rather than a (possibly empty) pay-as-you-go key.

It still runs the Claude CLI on this machine on request — only call it from a server
you would trust to do that.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# A grounded planning/critique turn is typically 15-90s; allow generous slack.
DEFAULT_TIMEOUT = 240

# The Anthropic API-key env vars OMLi refuses to let any Claude invocation see, so every
# call falls through to the interactive claude.ai / Claude Code subscription login instead
# of a metered pay-as-you-go key. Stripping BOTH is what "OMLi never uses a Claude API"
# means in practice.
_API_KEY_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def subscription_env() -> dict[str, str]:
    """A copy of the environment with the Anthropic API-key vars removed.

    Pass this to every `claude` subprocess (headless, terminal, or PTY) so it can only
    authenticate with the subscription login — never the metered API.
    """
    return {k: v for k, v in os.environ.items() if k not in _API_KEY_ENV}


def enforce_no_api() -> None:
    """Strip the Anthropic API-key vars from THIS process's environment (idempotent).

    Belt-and-suspenders for the whole server: called once at viz startup so even code
    that reads the ambient environment directly (e.g. the Claude Agent SDK) cannot reach
    a metered API key. Returns the names it removed for logging.
    """
    for k in _API_KEY_ENV:
        os.environ.pop(k, None)


def run_claude(prompt: str, cwd: Path, timeout: int = DEFAULT_TIMEOUT,
               model: str | None = None) -> tuple[bool, str]:
    """Run `claude -p <prompt>` in `cwd`; return (ok, text). Never raises.

    ``model`` selects a CLI model alias or id (e.g. "opus", "fable") — still on
    the subscription login, never a metered key. On failure `text` carries a
    short human-readable reason so callers can surface it.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        return False, "(empty prompt)"
    if model and not re.fullmatch(r"[A-Za-z0-9._:-]+", model):
        return False, f"(invalid model name {model!r})"

    claude = shutil.which("claude") or "claude"
    comspec = os.environ.get("COMSPEC", "cmd.exe") if sys.platform == "win32" else None
    # Deliver the prompt over STDIN, not as an argv element: multi-line prompts passed
    # through `cmd /c claude -p "<prompt>"` are cut off at the first newline by cmd.exe
    # (and long ones hit its 8191-char line limit), so Claude receives only the prompt's
    # opening paragraph. Same fix as omli.genesis.model._claude_generate.
    argv = ([comspec, "/c", claude, "-p"] if comspec else [claude, "-p"])
    if model:
        argv += ["--model", model]
    env = subscription_env()
    try:
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              input=prompt, env=env)
    except subprocess.TimeoutExpired:
        return False, f"(claude timed out after {timeout}s)"
    except FileNotFoundError:
        return False, "(claude CLI not found on PATH)"
    except Exception as exc:  # pragma: no cover - defensive
        return False, f"(failed to launch claude: {exc})"

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, out or err or f"(claude exited {proc.returncode})"
    return (True, out) if out else (False, "(claude returned an empty reply)")
