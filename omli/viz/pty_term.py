"""A ConPTY-backed interactive `claude` session ??? the engine behind the project page's
embedded terminal.

The Mind does not *execute* project work itself. When you tell it to work on a task it
opens a real, interactive Claude Code terminal **inside the project page**, seeded with a
ready-to-go end-to-end prompt, and hands off. You drive it ??? on the claude.ai / Claude
Code subscription login, never a metered API key (the environment is scrubbed by
``omli.viz.claude_cli.subscription_env`` before the process is spawned).

This module is transport-agnostic: it owns the pseudo-terminal (spawn / read / write /
resize / close); the WebSocket pump that relays bytes to the browser lives in the server.
It is Windows-only (pywinpty / ConPTY), matching the dev box; ``spawn_claude`` raises
``PtyUnavailable`` on any platform or install where a PTY can't be created, and the caller
degrades to the pop-out terminal (``/api/launch``).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from omli.engines.spec import ENGINES
from omli.viz.claude_cli import subscription_env


class PtyUnavailable(RuntimeError):
    """Raised when no interactive PTY can be created (wrong platform / missing pywinpty)."""


def _host_command(engine: str, prompt: str) -> tuple[list[str], Optional[Path]]:
    """Build the argv that launches an interactive engine ON THE HOST, seeded with `prompt`.

    Windows `claude` is an npm `.cmd` shim, so we go through the command processor. The
    prompt is written into a throwaway batch file rather than onto the command line: a
    long, multi-line, quote-bearing prompt corrupts command-line parsing (the same
    hazard `_open_claude_terminal` documents ??? it is what produces the
    "0x80070002 / system cannot find the file specified" launch failure), whereas a batch
    file carries it intact.
    Returns ``(argv, bat_path_to_clean_up_or_None)``.
    """
    spec = ENGINES[engine]
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    flags = " ".join(spec.tui_argv)
    invocation = f"{spec.cli} {flags}".strip()
    prompt = (prompt or "").strip()
    if not prompt:
        return [comspec, "/c", *invocation.split()], None
    # Collapse to one line and soften embedded double quotes so the bat stays well-formed.
    one_line = " ".join(prompt.split()).replace('"', "'")
    bat = Path(tempfile.gettempdir()) / f"omli_term_{uuid.uuid4().hex[:8]}.cmd"
    bat.write_text(f'@echo off\r\n{invocation} "{one_line}"\r\n', encoding="utf-8")
    return [comspec, "/c", str(bat)], bat


def _lane_command(engine: str, lane, cwd: Path, prompt: str) -> list[str]:
    """Build the argv that launches an interactive engine INSIDE `lane`.

    Reuses :func:`omli.isolation.launch.lane_argv` rather than assembling a second dispatch:
    that function already runs as the unprivileged lane user through a login shell (so the
    lane's proxy env applies), strips every metered API key inside the distro, imposes the
    engine's required environment, and shlex-quotes each argument ??? which also means the
    prompt needs no batch-file trick here, because nothing is re-tokenized.

    No prompt file: an interactive engine takes its opening prompt as a positional argument.
    """
    from omli.engines.spec import ALL_METERED_ENV
    from omli.isolation.launch import canonical_project_name, lane_argv, lane_cwd

    spec = ENGINES[engine]
    tail = [*spec.tui_argv]
    prompt = (prompt or "").strip()
    if prompt:
        tail.append(" ".join(prompt.split()))
    # canonical_project_name, not the host path's leaf: the viz server frequently runs from a
    # linked worktree (CLAUDE.md now tells every concurrent session to take one), whose
    # directory name is not the project's. Mapping the leaf sends the session to a directory
    # the lane has never had.
    work = lane_cwd(lane, cwd, name=canonical_project_name(cwd))
    return lane_argv(lane, spec.cli, tail, cwd=work,
                     strip_env=ALL_METERED_ENV, set_env=spec.spawn_env)


class PtySession:
    """One interactive Claude terminal running in a project directory.

    Thin wrapper over ``winpty.PtyProcess``: blocking ``read``/``write`` (the WS pump
    runs them in an executor thread) plus ``resize`` and ``close``. ``read`` returns an
    empty string at EOF instead of raising, so the pump can treat it as "session ended".
    """

    def __init__(self, argv: list[str], cwd: Path, *, rows: int = 30, cols: int = 100,
                 cleanup: Optional[Path] = None) -> None:
        try:
            from winpty import PtyProcess  # type: ignore
        except Exception as exc:  # pragma: no cover - platform dependent
            raise PtyUnavailable(f"pywinpty unavailable: {exc}") from exc
        self._cleanup = cleanup
        try:
            self.proc = PtyProcess.spawn(
                argv, cwd=str(cwd), env=subscription_env(),
                dimensions=(max(1, rows), max(1, cols)),
            )
        except Exception as exc:  # pragma: no cover - platform dependent
            self._unlink()
            raise PtyUnavailable(f"could not spawn PTY: {exc}") from exc

    def read(self, size: int = 4096) -> str:
        """Block until output is available; return "" once the session has ended."""
        try:
            return self.proc.read(size)
        except EOFError:
            return ""
        except Exception:
            return ""

    def write(self, data: str) -> None:
        if not data:
            return
        try:
            if self.proc.isalive():
                self.proc.write(data)
        except Exception:
            pass

    def resize(self, rows: int, cols: int) -> None:
        try:
            self.proc.setwinsize(max(1, int(rows)), max(1, int(cols)))
        except Exception:
            pass

    def alive(self) -> bool:
        try:
            return bool(self.proc.isalive())
        except Exception:
            return False

    def close(self) -> None:
        try:
            self.proc.terminate(force=True)
        except Exception:
            pass
        self._unlink()

    def _unlink(self) -> None:
        if self._cleanup is not None:
            try:
                self._cleanup.unlink(missing_ok=True)
            except Exception:
                pass
            self._cleanup = None


def spawn_engine(engine: str, cwd: Path, prompt: str = "", *, lane=None,
                 rows: int = 30, cols: int = 100) -> PtySession:
    """Start an interactive engine PTY, seeded with `prompt` if given.

    With ``lane`` (a sandboxed :class:`omli.isolation.schema.IsolationLane`) the engine runs
    INSIDE that lane's distro instead of on the host, and `cwd` is mapped to the in-lane
    clone. Without one it runs on the host, as before.

    **The lane is not decoration here, it is the gate.** An interactive engine cannot be held
    to an autonomy level the way a headless one can: grok's `--tools` allowlist, the mechanism
    `review` relies on, is headless-only and is ignored in a TUI ??? and this host's
    ``~/.grok/config.toml`` sets ``permission_mode = "always-approve"``, so an interactive grok
    on the host starts with no gate and the whole filesystem. In a lane the same session is
    ungated inside a container with default-deny egress, an allowlisted proxy, a non-root user
    and no ``/mnt/c``. So a lane is refused only when it cannot host the run, never silently
    downgraded to the host.

    Raises :class:`PtyUnavailable` on non-Windows platforms, when a PTY can't be made, or when
    the engine is not runnable where it was asked to run.
    """
    if engine not in ENGINES:
        raise PtyUnavailable(f"unknown engine {engine!r}; known: {sorted(ENGINES)}")
    if sys.platform != "win32":
        raise PtyUnavailable("embedded terminal is Windows-only (ConPTY)")

    if lane is not None and getattr(lane, "sandboxed", False):
        # Fail closed, exactly as the headless seam does: a missing in-lane binary must not
        # fall back to the host, or the terminal escapes the boundary it was asked for.
        from omli.isolation.launch import lane_binary_reason

        absent = lane_binary_reason(lane, ENGINES[engine].cli)
        if absent:
            raise PtyUnavailable(absent)
        if not shutil.which("wsl"):
            raise PtyUnavailable("wsl not found on PATH; cannot reach the lane")
        return PtySession(_lane_command(engine, lane, cwd, prompt), cwd,
                          rows=rows, cols=cols, cleanup=None)

    if not shutil.which(ENGINES[engine].cli):
        raise PtyUnavailable(f"{ENGINES[engine].cli} CLI not found on PATH")
    argv, bat = _host_command(engine, prompt)
    return PtySession(argv, cwd, rows=rows, cols=cols, cleanup=bat)


def spawn_claude(cwd: Path, prompt: str = "", *, rows: int = 30, cols: int = 100) -> PtySession:
    """Back-compat shim: an interactive Claude PTY on the host. Prefer :func:`spawn_engine`."""
    return spawn_engine("claude", cwd, prompt, rows=rows, cols=cols)


def _claude_command(prompt: str) -> tuple[list[str], Optional[Path]]:
    """Back-compat for tests: host argv for an interactive Claude session."""
    return _host_command("claude", prompt)
