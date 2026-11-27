"""Run an engine INSIDE an isolation lane, instead of merely checking one.

The gap this closes: ``omli.engines.run.run_engine`` already clamped autonomy to a lane's
ceiling and refused to spawn unless that lane's egress boundary was verified live ??? and then
spawned the engine **on the host anyway**. Every safety property was evaluated against a
container the work never entered. A lane was a policy object, not an execution target, so
"Sol runs in the container" was true of the paperwork and false of the process.

Four things have to move, and each is a way the naive version would be wrong:

* **the binary** ??? resolved in the distro, not by the host's ``PATH``. A host ``grok.exe`` is
  not the engine that would run in a Linux lane, and silently using it is the exact
  fail-*open* this must not do. Absent in the lane ??? refuse, with the remedy.
* **the working directory** ??? the in-distro clone, never a Windows path. The lane has no
  ``/mnt/c`` (that mount IS the boundary), so a host cwd would not resolve at all.
* **the prompt** ??? staged through ``\\\\wsl$`` into the distro's ``/tmp``. It cannot travel as
  a host path for the same reason.
* **the shell** ??? a LOGIN shell, deliberately. ``/etc/profile.d`` is where the lane publishes
  its proxy environment and its ``OMLI_CONTAINER`` marker; a non-login shell gets neither, so
  the engine would have no route to the network and would look broken rather than fenced.

The split here is the same one the rest of this package uses: pure argv construction (every
branch testable with no WSL) separated from the two impure helpers that touch a real distro.
"""

from __future__ import annotations

import shlex
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Optional, Sequence, Tuple

from omli.isolation.schema import IsolationLane

#: Where a staged prompt lands inside the distro. World-writable, and the same place
#: scripts/provision_lane.ps1 stages its own files for the same reason.
LANE_TMP = PurePosixPath("/tmp")

#: The unprivileged OS user a lane's work runs as. Not a domain string (Primitive 1) ??? it names
#: a local account, the same way ``egress.DEFAULT_PROXY_USER`` names the uid the egress hole is
#: pinned to, and it is overridable so it stays config rather than policy baked into core.
#:
#: ``scripts/provision_lane.sh`` is what actually CREATES this user, so the two must agree;
#: tests/test_isolation_launch.py reads the shell constant and fails if they drift. Running as
#: root instead would let the work dismantle the boundary confining it (`iptables -F`), which
#: is the whole reason the provisioner pins a non-root default in wsl.conf.
DEFAULT_LANE_USER = "omli"

#: (argv) -> (returncode, stdout). Injectable so every check is testable without WSL.
Probe = Callable[[Sequence[str]], Tuple[int, str]]


class LaneLaunchError(RuntimeError):
    """The lane cannot host this run. Raised only for programming errors (a lane with no
    distro or no workspace); a MISSING BINARY is data, not an exception ??? see
    :func:`lane_binary_reason`."""


def _require_sandboxed(lane: IsolationLane) -> Tuple[str, PurePosixPath]:
    if not lane.sandboxed:
        raise LaneLaunchError(
            f"lane {lane.lane_id!r} is isolation {lane.isolation!r}: there is no distro to run "
            f"inside. A host lane runs in the engine's own sandbox, on the host."
        )
    if lane.distro is None:
        raise LaneLaunchError(f"lane {lane.lane_id!r} is sandboxed but names no distro")
    if not lane.workspace:
        raise LaneLaunchError(f"lane {lane.lane_id!r} names no workspace to work in")
    return lane.distro.name, PurePosixPath(lane.workspace)


def lane_cwd(lane: IsolationLane, host_cwd: Path | str, *,
             name: Optional[str] = None) -> PurePosixPath:
    """Where ``host_cwd``'s project lives INSIDE the lane.

    A lane holds clones under its workspace, one per source repo, named after the repo. So a
    host path ``D:/work/OMLi`` becomes ``<workspace>/OMLi``. Only the final component is
    used, on purpose: the host's directory layout is not reproduced in the distro, and trying
    to map the whole path would just manufacture a directory that does not exist.

    Pass ``name`` when the host path's last component is NOT the project's name ??? a linked git
    worktree being the case that matters, since its directory is called something like
    ``gfs-lane-exec`` while the clone in the lane is ``OMLi``. Without it the mapping asks for
    a directory the lane does not have, ``cd`` fails, and the session dies on the first line.
    :func:`canonical_project_name` computes the right value; this stays pure so callers who
    already know the name need no subprocess.
    """
    _, workspace = _require_sandboxed(lane)
    leaf = name or Path(str(host_cwd)).name
    if not leaf:
        raise LaneLaunchError(f"cannot derive a project directory from host cwd {host_cwd!r}")
    return workspace / leaf


def canonical_project_name(host_cwd: Path | str) -> str:
    """The project's real directory name for ``host_cwd``, seeing through linked worktrees.

    ``git rev-parse --git-common-dir`` resolves to the MAIN repository's ``.git`` from any
    worktree, so its parent is the canonical checkout and that parent's name is what a clone
    of this project is called. Falls back to the path's own last component outside a repo.

    The same reasoning as ``Get-CloneName`` in scripts/provision_lane.ps1 ??? and the same bug it
    was written for, which is why this exists rather than being inlined at one call site.
    """
    path = Path(str(host_cwd))
    try:
        import subprocess
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip()).parent.name or path.name
    except Exception:  # pragma: no cover - git missing / not a repo
        pass
    return path.name


def lane_argv(
    lane: IsolationLane,
    cli: str,
    tail: Sequence[str],
    *,
    cwd: PurePosixPath | str,
    user: str = DEFAULT_LANE_USER,
    strip_env: Sequence[str] = (),
    set_env: Optional[Mapping[str, str]] = None,
) -> list[str]:
    """The host-side argv that runs ``cli tail`` inside ``lane``. Pure.

    Runs as ``user`` (the unprivileged lane user ??? never root, or the run could dismantle the
    boundary it is supposed to be confined by) through ``bash -lc`` so the lane's profile
    scripts apply.

    ``strip_env`` names environment variables to unset *inside* the distro. The host-side
    ``subscription_env`` cannot reach in here: the distro has its own environment, so a
    metered API key configured in the lane would otherwise be visible to the engine and the
    subscription-only invariant would hold on one side of the boundary only.
    """
    distro, _ = _require_sandboxed(lane)
    inner: list[str] = ["cd", shlex.quote(str(cwd)), "&&", "exec"]
    if strip_env or set_env:
        inner.append("env")
        for name in strip_env:
            inner += ["-u", shlex.quote(name)]
        # Imposed values come AFTER the unsets so a name in both ends up set, not removed.
        for name, value in (set_env or {}).items():
            inner.append(shlex.quote(f"{name}={value}"))
    inner.append(shlex.quote(cli))
    inner += [shlex.quote(str(a)) for a in tail]
    return ["wsl", "-d", distro, "-u", user, "--", "bash", "-lc", " ".join(inner)]


# --------------------------------------------------------------------------- impure helpers
def lane_binary_reason(lane: IsolationLane, cli: str, *,
                       probe: Optional[Probe] = None) -> Optional[str]:
    """Why ``cli`` cannot be run in ``lane``, or ``None`` if it is there. Never raises.

    Fail closed: anything other than a confirmed hit is a refusal. "I could not check" and
    "it is not installed" must lead to the same place, because the alternative is falling back
    to the host binary ??? which would run an ungated engine outside the container whose
    boundary the caller just verified.
    """
    distro, _ = _require_sandboxed(lane)
    run = probe or _default_probe
    rc, out = run(["wsl", "-d", distro, "--", "bash", "-lc", f"command -v {shlex.quote(cli)}"])
    if rc == 0 and out.strip():
        return None
    return (
        f"{cli!r} is not installed inside lane {lane.lane_id!r} (distro {distro!r}), so the "
        f"work cannot run there. Refusing to fall back to the host binary: that would put an "
        f"engine outside the boundary this lane exists to impose. Install {cli!r} in the "
        f"distro (and log it in to its own subscription there), then retry."
    )


def stage_prompt(lane: IsolationLane, text: str, *,
                 write: Optional[Callable[[str, str], None]] = None,
                 name: str = "omli-engine-prompt.md") -> PurePosixPath:
    """Write ``text`` into the distro's /tmp and return its IN-DISTRO path.

    Goes through the ``\\\\wsl$`` share rather than a host temp file, because the lane has no
    ``/mnt/c`` to read one from. UTF-8 with LF and no BOM: the same three properties
    provision_lane.ps1 needs for staged files, for the same reasons (a BOM breaks a Linux
    parser, CRLF breaks a shebang).
    """
    distro, _ = _require_sandboxed(lane)
    target = PurePosixPath(LANE_TMP) / name
    unc = rf"\\wsl$\{distro}\tmp\{name}"
    (write or _default_write)(unc, text)
    return target


def _default_probe(argv: Sequence[str]) -> Tuple[int, str]:
    import subprocess
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60)
    except Exception as exc:  # pragma: no cover - env dependent
        return 1, f"(probe failed: {exc})"
    return proc.returncode, proc.stdout or ""


def _default_write(unc_path: str, text: str) -> None:  # pragma: no cover - needs a live distro
    data = text.replace("\r\n", "\n").encode("utf-8")
    with open(unc_path, "wb") as fh:
        fh.write(data)
