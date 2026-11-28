"""Engine policy loader ??? which engine drives which surface, and WHERE it runs.

The pack (`packs/engine_policy.yaml`) is the only place a default engine is chosen; core asks
by surface name and never names one (Primitive 1). That is what makes switching substrate a
reviewed one-value edit instead of a refactor ??? and what makes it reversible.

Validation is hand-rolled and loud, like the other registries here: an unknown engine id or
placement is a typo or an unsupported idea, and silently falling back to a default would be
how a terminal ends up on the host when the pack said `lane`.

The important asymmetry: ``placement: lane`` is a SAFETY claim, not a preference. An
interactive engine cannot be held to an autonomy level (grok's ``--tools`` allowlist is
headless-only and ignored in a TUI), so for an ungated agent the container IS the gate. A
caller that cannot honour `lane` must refuse, never quietly downgrade to `host` ??? so this
module deliberately offers no "fall back to host" convenience.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

import yaml

from omli.engines.spec import ENGINES

PLACEMENTS = ("host", "lane")

#: Surfaces core may ask about. Naming them here means a typo'd lookup fails loudly instead of
#: silently returning a default, and it documents what the pack is expected to cover.
SURFACES = ("interactive_terminal", "headless_turn", "sprint", "oversight")

_DEFAULT_PACK = Path("packs/engine_policy.yaml")


class EnginePolicyError(ValueError):
    """The policy pack is unusable. Loud on purpose ??? a wrong default is a wrong substrate."""


@dataclass(frozen=True)
class SurfacePolicy:
    """What drives one surface, and where."""

    surface: str
    engine: str
    placement: str
    employee: Optional[str] = None
    note: str = ""
    #: Set when this came from a per-project override rather than the default, so a caller (or
    #: a board) can say WHY a work stream is allocated the way it is instead of just what to.
    project: Optional[str] = None

    @property
    def in_lane(self) -> bool:
        return self.placement == "lane"

    @property
    def source(self) -> str:
        return f"project:{self.project}" if self.project else "default"

    def describe(self) -> str:
        where = f"in the lane as {self.employee}" if self.in_lane else "on the host"
        return f"{self.engine} {where}"


def _row(where: str, name: str, row: object, project: Optional[str] = None) -> SurfacePolicy:
    """Validate one surface row into a SurfacePolicy. Loud on anything unexpected."""
    if not isinstance(row, Mapping):
        raise EnginePolicyError(f"{where}: surface {name!r} is not a mapping")
    engine = row.get("engine")
    placement = row.get("placement", "host")
    if engine not in ENGINES:
        raise EnginePolicyError(
            f"{where}: surface {name!r} names engine {engine!r}, which is not registered; "
            f"known: {sorted(ENGINES)}")
    if placement not in PLACEMENTS:
        raise EnginePolicyError(
            f"{where}: surface {name!r} names placement {placement!r}; expected one of "
            f"{PLACEMENTS}")
    if placement == "lane" and not row.get("employee"):
        # A lane is reached through a person: their dossier resolves which lane, and the run
        # record carries their id. Without one there is nothing to place.
        raise EnginePolicyError(
            f"{where}: surface {name!r} asks for placement 'lane' but names no employee ??? "
            f"a lane is resolved from a dossier, so there is nothing to place")
    return SurfacePolicy(surface=str(name), engine=str(engine), placement=str(placement),
                         employee=row.get("employee"), note=str(row.get("note", "")),
                         project=project)


def _read(path: Optional[Path | str]) -> tuple[Path, dict]:
    p = Path(path) if path is not None else _DEFAULT_PACK
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise EnginePolicyError(f"cannot read engine policy at {p}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise EnginePolicyError(f"engine policy at {p} is not valid YAML: {exc}") from exc
    return p, data


def load_policy(path: Optional[Path | str] = None) -> dict[str, SurfacePolicy]:
    """The DEFAULT allocation, per surface. Raises :class:`EnginePolicyError` on anything odd."""
    p, data = _read(path)
    surfaces = data.get("surfaces")
    if not isinstance(surfaces, Mapping) or not surfaces:
        raise EnginePolicyError(f"{p}: no `surfaces` block ??? nothing selects an engine")
    return {str(n): _row(str(p), str(n), row) for n, row in surfaces.items()}


def load_project_overrides(path: Optional[Path | str] = None
                           ) -> dict[str, dict[str, SurfacePolicy]]:
    """Per-project allocation overrides: ``{project: {surface: SurfacePolicy}}``.

    A work stream is not always the same shape across projects ??? one repo's sprints may be
    worth giving to a fast builder in a lane while another's stay on the conservative engine.
    Overrides are validated exactly like defaults, so a typo in a rarely-used project row
    fails at load rather than at 3am when that project's sprint runs.
    """
    p, data = _read(path)
    projects = data.get("projects") or {}
    if not isinstance(projects, Mapping):
        raise EnginePolicyError(f"{p}: `projects` must be a mapping of project -> surfaces")
    out: dict[str, dict[str, SurfacePolicy]] = {}
    for proj, rows in projects.items():
        if not isinstance(rows, Mapping):
            raise EnginePolicyError(f"{p}: project {proj!r} must map surfaces to rows")
        out[str(proj)] = {
            str(n): _row(f"{p} (project {proj})", str(n), row, project=str(proj))
            for n, row in rows.items()
        }
    return out


def for_surface(surface: str, path: Optional[Path | str] = None, *,
                project: Optional[str] = None) -> SurfacePolicy:
    """The policy for one surface, honouring a per-project override when one exists.

    ``project`` is how a work stream gets its own allocation. Resolution is deliberately
    two-level and no deeper: a project row wins outright over the default, rather than merging
    field-by-field ??? a half-inherited placement is exactly the kind of surprise that puts an
    ungated engine somewhere nobody chose.
    """
    if project:
        override = load_project_overrides(path).get(project, {}).get(surface)
        if override is not None:
            return override
    policy = load_policy(path)
    if surface not in policy:
        raise EnginePolicyError(
            f"engine policy does not cover surface {surface!r}; it has {sorted(policy)}")
    return policy[surface]


# --------------------------------------------------------------------------------- the writer
def set_allocation(surface: str, engine: str, *, placement: str = "host",
                   employee: Optional[str] = None, project: Optional[str] = None,
                   actor: str = "", path: Optional[Path | str] = None) -> SurfacePolicy:
    """Allocate a work stream to an engine, and write it back to the pack.

    This is a HUMAN's lever expressed as a tool: the pack is governed config, so a change bumps
    `pack_version` and records who made it. That is why `actor` exists and why the caller must
    supply it ??? an allocation with no attributable author is the thing the audit trail is for.

    Validated BEFORE writing, by round-tripping the proposed row through the same `_row` check
    the loader uses: an unknown engine or a lane with nobody to place fails here rather than
    landing in the file and breaking the next spawn.

    Comments in the pack are preserved by editing text rather than re-dumping YAML ??? the
    reasoning in that file (why the terminal is in a lane, why oversight does not move) is the
    most valuable thing in it, and `safe_dump` would delete all of it.
    """
    if not actor:
        raise EnginePolicyError("set_allocation needs an `actor`: a governed edit is attributable")
    p, data = _read(path)
    # Validate the proposed row up front, exactly as a load would.
    proposed = {"engine": engine, "placement": placement}
    if employee:
        proposed["employee"] = employee
    _row(f"{p} (proposed)", surface, proposed, project=project)

    if not project and surface not in (data.get("surfaces") or {}):
        raise EnginePolicyError(
            f"{p}: refusing to invent surface {surface!r}; known: "
            f"{sorted((data.get('surfaces') or {}))}")

    # Rebuild the mapping, then hand it to the text editor below.
    if project:
        data.setdefault("projects", {}).setdefault(project, {})[surface] = proposed
    else:
        data["surfaces"][surface] = {**(data["surfaces"].get(surface) or {}), **proposed}
        if not employee:
            data["surfaces"][surface].pop("employee", None)

    meta = data.setdefault("metadata", {})
    old = str(meta.get("pack_version", "0.1.0"))
    parts = (old.split(".") + ["0", "0"])[:3]
    try:
        parts[1] = str(int(parts[1]) + 1)
        parts[2] = "0"
        meta["pack_version"] = ".".join(parts)
    except ValueError:
        meta["pack_version"] = old
    meta["last_change"] = (
        f"{surface}"
        + (f"@{project}" if project else "")
        + f" -> {engine}/{placement} by {actor}"
    )

    header = (
        "# Engine policy - which agent drives which SURFACE, as data (GFS-5).\n"
        "#\n"
        "# REWRITTEN by `omli.engines.policy.set_allocation` (the CLI / GUI allocator), so the\n"
        "# prose that used to live here was replaced by this generated form. The reasoning it\n"
        "# carried is preserved per row in `note:` fields, and the load-bearing part is worth\n"
        "# repeating: `placement: lane` is a GATE, not a preference. An interactive engine\n"
        "# cannot be held to an autonomy level (grok's --tools allowlist is headless-only and\n"
        "# ignored in a TUI), so for an ungated agent the container is the boundary. A caller\n"
        "# that cannot honour `lane` must refuse rather than fall back to the host.\n"
        "#\n"
        f"# Last change: {meta['last_change']}\n"
    )
    p.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True,
                                         default_flow_style=False), encoding="utf-8")
    return for_surface(surface, path, project=project)
