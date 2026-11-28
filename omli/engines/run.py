"""Headless engine invocation — the one safe seam every engine spawn goes through.

Generalizes `omli.viz.claude_cli.run_claude` to any registered engine (Primitive 1: the
engine table is data in `omli.engines.spec`). The safety model is defined once, here:

* the cwd is a resolved, trusted `Path` (callers derive it from the project registry,
  never a raw client string),
* the prompt is delivered over stdin or a temp prompt-file — never argv — so there is no
  shell interpolation, no cmd.exe newline truncation, no command-line length limit,
* every metered API-key env var any engine knows about is stripped
  (:func:`subscription_env`), so a spawn can only authenticate with its interactive
  subscription login — the M2 no-metered-API guard, extended to Codex and Grok.

It still runs a coding agent on this machine on request — only call it from code you
would trust to do that (the sprint runner, the viz server).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from omli.engines.autonomy import autonomy_blocked_reason, clamp_autonomy
from omli.engines.spec import ALL_METERED_ENV, ENGINES, build_argv

if TYPE_CHECKING:  # pragma: no cover - typing only (avoids an import cycle at runtime)
    from omli.isolation.schema import IsolationLane

# A sprint is a long-running agent session, not a single reply turn.
DEFAULT_TIMEOUT = 3600

# (argv, cwd, stdin_text, env, timeout_s) -> (returncode, stdout, stderr)
Spawn = Callable[[list[str], str, Optional[str], dict, int], tuple[int, str, str]]


def subscription_env() -> dict[str, str]:
    """A copy of the environment with EVERY engine's metered API-key vars removed.

    Pass this to every engine subprocess so it can only authenticate with the
    subscription login — never a pay-as-you-go key. Same invariant as
    `omli.viz.claude_cli.subscription_env` (and enforce_no_api), widened to all engines.
    """
    return {k: v for k, v in os.environ.items() if k not in ALL_METERED_ENV}


@dataclass(frozen=True)
class EngineResult:
    """Outcome of one headless engine run — what the run log and callers need."""

    engine: str
    ok: bool
    text: str
    returncode: Optional[int] = None
    duration_s: float = 0.0
    cmd: str = ""


def _default_spawn(argv: list[str], cwd: str, stdin_text: Optional[str],
                   env: dict, timeout_s: int) -> tuple[int, str, str]:
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout_s,
                          input=stdin_text, env=env)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _run_in_lane(
    engine: str,
    spec,
    prompt: str,
    cwd: Path,
    lane: "IsolationLane",
    *,
    autonomy: str,
    model: Optional[str],
    timeout: int,
    spawn: Optional[Spawn],
) -> EngineResult:
    """Run the engine INSIDE the lane's distro, never on the host.

    The interactive seam (``omli.viz.pty_term.spawn_engine``) has done this since the lane
    catalog landed; this seam only ever *clamped autonomy* to the lane's ceiling and then
    spawned on the host anyway. So a lane could be resolved, honoured as a cap, and still
    not be entered — which makes `placement: lane` a suggestion at exactly the layer where
    it is supposed to be a gate.

    Fail-closed like its interactive twin: a missing in-lane binary or an unreachable
    distro is refused, never quietly downgraded to the host, because falling back is how a
    run escapes the boundary it asked for.
    """
    from omli.isolation.launch import (
        canonical_project_name,
        lane_argv,
        lane_binary_reason,
        lane_cwd,
        stage_prompt,
    )

    absent = lane_binary_reason(lane, spec.cli)
    if absent:
        return EngineResult(engine=engine, ok=False, text=f"(lane: {absent})")
    if not shutil.which("wsl"):
        return EngineResult(engine=engine, ok=False,
                            text="(lane: wsl not found on PATH; cannot reach the lane)")

    # canonical_project_name, not the host leaf: a linked worktree's directory name is not
    # the project's, and mapping the leaf sends the run to a directory the lane never had.
    work = lane_cwd(lane, cwd, name=canonical_project_name(cwd))
    prompt_file = stage_prompt(lane, prompt) if spec.prompt_via == "file" else None
    stdin_text = None if prompt_file is not None else prompt

    tail = build_argv(engine, autonomy=autonomy, model=model, cwd=work,
                      prompt_file=prompt_file)
    argv = lane_argv(lane, spec.cli, tail, cwd=work,
                     strip_env=ALL_METERED_ENV, set_env=spec.spawn_env)

    started = time.monotonic()
    try:
        code, out, err = (spawn or _default_spawn)(
            argv, str(cwd), stdin_text, subscription_env(), timeout)
    except subprocess.TimeoutExpired:
        return EngineResult(engine=engine, ok=False, cmd=" ".join(argv),
                            duration_s=time.monotonic() - started,
                            text=f"({spec.label} timed out after {timeout}s in {lane.lane_id})")
    except Exception as exc:  # noqa: BLE001 - defensive; a lane failure is never a host fallback
        return EngineResult(engine=engine, ok=False, cmd=" ".join(argv),
                            text=f"(lane {lane.lane_id}: failed to launch {spec.cli}: {exc})")

    duration = time.monotonic() - started
    out, err = (out or "").strip(), (err or "").strip()
    if code != 0:
        return EngineResult(engine=engine, ok=False, returncode=code, duration_s=duration,
                            cmd=" ".join(argv),
                            text=out or err or f"({spec.label} exited {code} in {lane.lane_id})")
    if not out:
        return EngineResult(engine=engine, ok=False, returncode=code, duration_s=duration,
                            cmd=" ".join(argv),
                            text=f"({spec.label} returned an empty reply in {lane.lane_id})")
    return EngineResult(engine=engine, ok=True, returncode=code, duration_s=duration,
                        cmd=" ".join(argv), text=out)


def run_engine(
    engine: str,
    prompt: str,
    cwd: Path,
    *,
    autonomy: str = "build",
    model: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    spawn: Optional[Spawn] = None,
    lane: Optional["IsolationLane"] = None,
) -> EngineResult:
    """Run one engine headlessly on `prompt` in `cwd`; never raises.

    On failure `text` carries a short human-readable reason so callers can surface it.
    When the caller resolved an isolation ``lane`` (``omli.isolation.resolve``), the
    lane's ceiling governs: the requested autonomy is clamped to it here, at the
    universal seam, so no caller can exceed the substrate its persona is placed on.
    """
    spec = ENGINES.get(engine)
    if spec is None:
        return EngineResult(engine=engine, ok=False,
                            text=f"(unknown engine {engine!r}; known: {sorted(ENGINES)})")
    prompt = (prompt or "").strip()
    if not prompt:
        return EngineResult(engine=engine, ok=False, text="(empty prompt)")

    # Lane cap (Primitive 2, blg-ba13807a2dc6): the lane's ceiling is a hard cap on the
    # request — a dossier or CLI flag can never out-privilege the lane.
    if lane is not None:
        autonomy = clamp_autonomy(autonomy, lane.autonomy_ceiling)

    # Cross into the lane only when we are NOT already inside one. A process running in the
    # distro that dispatches through `wsl` again would nest a second container hop and land
    # somewhere nobody chose — so "already inside" and "must cross in" are different states
    # and only the second one dispatches.
    from omli.engines.environment import in_container

    in_lane = (lane is not None
               and bool(getattr(lane, "sandboxed", False))
               and not in_container())

    # Sandbox gate (Primitive 2): full autonomy may only run inside a container. This is the
    # universal, fail-closed seam — every engine spawn passes through here, so no caller can
    # launch `full` on the bare host regardless of how it resolved autonomy.
    #
    # Dispatching INTO a sandboxed lane satisfies that requirement: the container is the
    # external sandbox the gate asks for. Without this, `in_container()` is read on the HOST
    # — which is False by definition when we are about to cross into the distro — and the
    # gate would refuse the one placement that actually makes `full` safe.
    blocked = autonomy_blocked_reason(autonomy, sandboxed=True if in_lane else None)
    if blocked:
        return EngineResult(engine=engine, ok=False, text=f"(blocked: {blocked})")

    if in_lane:
        return _run_in_lane(engine, spec, prompt, cwd, lane, autonomy=autonomy,
                            model=model, timeout=timeout, spawn=spawn)

    binary = shutil.which(spec.cli) or spec.cli
    prompt_file: Optional[Path] = None
    stdin_text: Optional[str] = None
    try:
        if spec.prompt_via == "file":
            fd, name = tempfile.mkstemp(prefix=f"omli-{engine}-", suffix=".md", text=True)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(prompt)
            prompt_file = Path(name)
        else:
            stdin_text = prompt

        tail = build_argv(engine, autonomy=autonomy, model=model, cwd=cwd,
                          prompt_file=prompt_file)
        # npm/PowerShell shims (claude, codex) can't be CreateProcess'd directly on
        # Windows; route through COMSPEC like claude_cli does. Real .exe (grok) spawns fine
        # either way, so one uniform rule keeps the seam simple.
        if sys.platform == "win32":
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            argv = [comspec, "/c", binary, *tail]
        else:
            argv = [binary, *tail]

        started = time.monotonic()
        try:
            code, out, err = (spawn or _default_spawn)(
                argv, str(cwd), stdin_text, subscription_env(), timeout)
        except subprocess.TimeoutExpired:
            return EngineResult(engine=engine, ok=False, cmd=" ".join(argv),
                                duration_s=time.monotonic() - started,
                                text=f"({spec.label} timed out after {timeout}s)")
        except FileNotFoundError:
            return EngineResult(engine=engine, ok=False, cmd=" ".join(argv),
                                text=f"({spec.cli} CLI not found on PATH)")
        except Exception as exc:  # pragma: no cover - defensive
            return EngineResult(engine=engine, ok=False, cmd=" ".join(argv),
                                text=f"(failed to launch {spec.cli}: {exc})")

        duration = time.monotonic() - started
        out, err = out.strip(), err.strip()
        if code != 0:
            return EngineResult(engine=engine, ok=False, returncode=code,
                                duration_s=duration, cmd=" ".join(argv),
                                text=out or err or f"({spec.label} exited {code})")
        if not out:
            return EngineResult(engine=engine, ok=False, returncode=code,
                                duration_s=duration, cmd=" ".join(argv),
                                text=f"({spec.label} returned an empty reply)")
        return EngineResult(engine=engine, ok=True, returncode=code,
                            duration_s=duration, cmd=" ".join(argv), text=out)
    finally:
        if prompt_file is not None:
            try:
                prompt_file.unlink()
            except OSError:
                pass


def run_headless_turn(
    prompt: str,
    cwd: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    model: Optional[str] = None,
    autonomy: str = "review",
    surface: str = "headless_turn",
    project: Optional[str] = None,
    policy_path: Optional[Path | str] = None,
    engine: Optional[str] = None,
    spawn: Optional[Spawn] = None,
) -> tuple[bool, str]:
    """One-shot headless turn that honours ``packs/engine_policy.yaml`` (GFS-4).

    Drop-in shape for legacy ``run_claude(prompt, cwd, timeout=..., model=...)``
    callers: returns ``(ok, text)`` and never raises. The engine is chosen from
    the policy pack by *surface* (default ``headless_turn`` → grok), never from
    a hard-coded binary name in the caller. Pass ``engine=`` only to override
    the pack for a deliberate one-off (tests, explicit operator choice).

    Autonomy defaults to ``review`` — these are critique / plan / garnish turns,
    not multi-file build sprints (those go through :func:`run_engine` via the
    sprint surface).
    """
    if engine is None:
        from omli.engines.policy import for_surface

        engine = for_surface(surface, policy_path, project=project).engine
    result = run_engine(
        engine,
        prompt,
        cwd,
        autonomy=autonomy,
        model=model,
        timeout=timeout,
        spawn=spawn,
    )
    return result.ok, result.text
