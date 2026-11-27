"""Engine registry ??? the ONLY place a coding-agent CLI's shape is named (data, not code).

Mirrors the packs pattern (`packs/projects.yaml`, `packs/bridge_targets.yaml`): each
`EngineSpec` row describes how to invoke one agentic CLI headlessly ??? binary, how the
prompt is delivered, what each autonomy level maps to on its command line, and which
metered API-key env vars must be stripped so only the subscription login can authenticate.
`omli.engines.run` stays generic; adding an engine means adding a row here.

Autonomy levels (one vocabulary across engines):
  * ``review`` ??? read/plan only; the engine must not change the working tree.
  * ``build``  ??? file edits auto-approved inside the project; the default for sprints.
  * ``full``   ??? no permission gates at all. Reserve for externally-sandboxed runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Tuple

AUTONOMY_LEVELS = ("review", "build", "full")


@dataclass(frozen=True)
class EngineSpec:
    """One agentic CLI: how to spawn it headlessly and keep it subscription-only."""

    key: str                      # engine id used everywhere (roadmap YAML, CLI flags)
    cli: str                      # binary name resolved on PATH
    label: str                    # human name for logs / boards
    agent_doc: str                # the project instructions file this engine reads
    metered_env: Tuple[str, ...]  # API-key env vars stripped before every spawn
    prompt_via: str               # "stdin" | "file" — how the prompt is delivered
    base_argv: Tuple[str, ...]    # argv after the binary, before autonomy/model flags
    autonomy_argv: Mapping[str, Tuple[str, ...]]  # autonomy level -> extra flags
    model_flag: str = "--model"   # flag that selects a model, when one is requested
    cwd_flag: Optional[str] = None  # engines that want the workdir as a flag too
    # Interactive (PTY) flags. Grok needs --no-alt-screen inside xterm.js panes.
    tui_argv: Tuple[str, ...] = ()
    # Env imposed at spawn (host and lane). Empty by default; data, not hard-coded in run.
    spawn_env: Mapping[str, str] = field(default_factory=dict)


ENGINES: dict[str, EngineSpec] = {
    # Claude Code ??? claude.ai / Claude Code subscription login (M2 guard).
    "claude": EngineSpec(
        key="claude",
        cli="claude",
        label="Claude Code",
        agent_doc="CLAUDE.md",
        metered_env=("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
        prompt_via="stdin",
        base_argv=("-p",),
        autonomy_argv={
            "review": (),
            "build": ("--permission-mode", "acceptEdits"),
            "full": ("--dangerously-skip-permissions",),
        },
    ),
    # OpenAI Codex CLI ??? ChatGPT subscription login (`codex login`). `exec -` reads the
    # prompt from stdin; the sandbox flag is the autonomy gate.
    "codex": EngineSpec(
        key="codex",
        cli="codex",
        label="Codex",
        agent_doc="AGENTS.md",
        metered_env=("OPENAI_API_KEY",),
        prompt_via="stdin",
        base_argv=("exec", "-", "--skip-git-repo-check"),
        autonomy_argv={
            "review": ("--sandbox", "read-only"),
            "build": ("--sandbox", "workspace-write"),
            "full": ("--sandbox", "danger-full-access"),
        },
        model_flag="-m",
        cwd_flag="--cd",
    ),
    # xAI Grok CLI ??? grok.com / X subscription OAuth login (`grok login`). No stdin
    # prompt path, so the prompt travels via --prompt-file; permission modes gate edits.
    "grok": EngineSpec(
        key="grok",
        cli="grok",
        label="Grok",
        agent_doc="AGENTS.md",
        metered_env=("XAI_API_KEY", "GROK_API_KEY"),
        prompt_via="file",
        # Headless grok defaults to a tiny turn budget and stops mid-task without it
        # (probed 2026-07-08: pytest-and-report died in 2 turns; --max-turns 40 finished).
        # 200 covers a real sprint; claude/codex have no such cap to mirror.
        base_argv=("--max-turns", "200"),
        autonomy_argv={
            "review": ("--permission-mode", "plan"),
            # Grok headless has NO approval channel, and each gated tool silently ends
            # the run (probed 2026-07-08): acceptEdits blocks even file writes; plain
            # "auto" allows writes but blocks shell commands (so it can't run tests);
            # dontAsk blocks commands too. --always-approve executes commands, BUT
            # auto mode still runs a permission CLASSIFIER per command ??? a flagged
            # command (debug log: "auto mode: classifier blocked ??? prompting user")
            # cancels the whole run (PermissionCancelled). So build handles edit-heavy
            # sprints but can die on command-heavy ones; only full (bypassPermissions)
            # skips the classifier and reliably runs tests/linters. Dedicate grok
            # command-heavy work with --autonomy full; its --sandbox profiles are the
            # future way to make that safer (codex-style).
            "build": ("--permission-mode", "auto", "--always-approve"),
            "full": ("--permission-mode", "bypassPermissions", "--always-approve"),
        },
        model_flag="-m",
        cwd_flag="--cwd",
        tui_argv=("--no-alt-screen",),
    ),
}

# Every metered key any engine knows about ??? stripped from EVERY spawn, whatever the
# engine, so no run can quietly fall back to a pay-as-you-go key.
ALL_METERED_ENV: Tuple[str, ...] = tuple(
    sorted({var for spec in ENGINES.values() for var in spec.metered_env})
)


def build_argv(
    engine: str,
    *,
    autonomy: str = "build",
    model: Optional[str] = None,
    cwd: Optional[Path] = None,
    prompt_file: Optional[Path] = None,
) -> list[str]:
    """The engine's argv AFTER the binary ??? pure and deterministic (unit-testable).

    The binary itself (and any Windows COMSPEC shim) is prepended by the runner; this
    function only encodes the shape declared in the spec table.
    """
    spec = ENGINES.get(engine)
    if spec is None:
        raise KeyError(f"unknown engine {engine!r}; known: {sorted(ENGINES)}")
    if autonomy not in AUTONOMY_LEVELS:
        raise ValueError(f"unknown autonomy {autonomy!r}; expected one of {AUTONOMY_LEVELS}")

    argv = list(spec.base_argv)
    argv += list(spec.autonomy_argv.get(autonomy, ()))
    if model:
        argv += [spec.model_flag, model]
    if spec.cwd_flag and cwd is not None:
        argv += [spec.cwd_flag, str(cwd)]
    if spec.prompt_via == "file":
        if prompt_file is None:
            raise ValueError(f"engine {engine!r} delivers its prompt via file; none given")
        argv += ["--prompt-file", str(prompt_file)]
    return argv
