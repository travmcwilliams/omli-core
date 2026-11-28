"""Run-environment descriptor + digest — keys engine-run capability history to WHERE it ran.

Two jobs, one seam:
* ``environment_descriptor`` / ``environment_digest`` stamp each ``var/engine_runs.jsonl``
  record so APS capability history becomes environment-keyed (runs on an equivalent
  environment share a digest; a move into a container changes it).
* ``in_container`` is the deterministic predicate the autonomy contract will use to permit
  the ``full`` ceiling ONLY inside an external sandbox — the same fact, reused.

Pure, offline, stdlib-only, zero domain strings (Primitive 1). The descriptor is small and
reconstructable, so the digest can be re-derived and verified — never a bare opaque hash.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
from pathlib import Path
from typing import Optional

CONTAINER_KINDS = ("host", "wsl2", "docker")


def _proc_version() -> str:
    """Contents of ``/proc/version`` if present (Linux/WSL), else '' (Windows/macOS)."""
    try:
        return Path("/proc/version").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def container_kind() -> str:
    """Classify the execution sandbox: ``'host' | 'wsl2' | 'docker'`` — deterministic.

    An explicit ``OMLI_CONTAINER`` env override wins, so a provisioning script can declare
    the lane without depending on kernel fingerprints; otherwise we sniff ``/.dockerenv``
    and ``/proc/version``. On the bare Windows host today this is ``'host'``.
    """
    override = os.environ.get("OMLI_CONTAINER", "").strip().lower()
    if override in CONTAINER_KINDS:
        return override
    if Path("/.dockerenv").exists():
        return "docker"
    if "microsoft" in _proc_version().lower():
        return "wsl2"
    return "host"


def in_container() -> bool:
    """True when running inside an external sandbox (not the bare host).

    This is the predicate the APS autonomy contract uses to permit the ``full`` ceiling.
    Today, on the bare host, it is ``False``.
    """
    return container_kind() != "host"


def environment_descriptor() -> dict[str, str]:
    """A small, stable, reconstructable description of the run environment.

    Deliberately excludes host-identity (hostname/user) so the digest keys *capability*,
    not *machine*: two equivalent environments collide by design.
    """
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "container_kind": container_kind(),
    }


def environment_digest(descriptor: Optional[dict] = None) -> str:
    """Short, stable digest over the canonicalized descriptor: ``'env-' + 12 hex``.

    Pass a descriptor to key an already-captured environment (and to prove the digest is
    reconstructable); omit it to digest the current one.
    """
    desc = descriptor if descriptor is not None else environment_descriptor()
    blob = json.dumps(desc, sort_keys=True, separators=(",", ":"))
    return "env-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
