"""Lane resolution at spawn — the dispatch path's read of the isolation-lane catalog.

Closes blg-ba13807a2dc6: ``packs/isolation_lanes.yaml`` was authored, validated, and
tested, but nothing on the dispatch path read it — the employee dossier alone decided
the autonomy ceiling. Now the lane governs (Primitive 2, a deterministic pre-spawn
gate): :func:`resolve_lane` maps a persona to its catalog lane, and
:func:`lane_capped_ceiling` clamps the dossier's ceiling by the lane's, so a dossier
can never exceed the substrate it is placed on.

Fail-closed by construction:

* hub has no catalog        -> :data:`UNPLACED_LANE` (bare host, MINIMUM autonomy)
* persona in no lane        -> :data:`UNPLACED_LANE`
* catalog present + invalid -> ``LaneError`` (loud — a broken boundary description
  must stop the spawn, not silently degrade into "everyone unplaced")

Names no lane, persona, or engine itself (Primitive 1) — the catalog is the data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from omli.context.composer import hub_root
from omli.engines.autonomy import clamp_autonomy
from omli.engines.spec import AUTONOMY_LEVELS
from omli.isolation.schema import IsolationLane, LaneRegistry, load_registry

LANES_PACK = "packs/isolation_lanes.yaml"

# The fallback for a persona no lane places: bare host at the MOST restrictive level.
# Synthetic rather than read from data, so catalog drift can never widen it.
UNPLACED_LANE = IsolationLane(
    lane_id="unplaced-fail-closed",
    label="Unplaced persona - most restrictive fallback (host, minimum autonomy)",
    isolation="host",
    autonomy_ceiling=AUTONOMY_LEVELS[0],
    network="host",
)


def lanes_path(hub: Optional[Path] = None) -> Path:
    return (hub or hub_root()) / LANES_PACK


def load_lanes(hub: Optional[Path] = None) -> Optional[LaneRegistry]:
    """The hub's lane catalog, or ``None`` when it has none (callers fall back closed).

    A present-but-invalid catalog raises ``LaneError`` instead of returning ``None``.
    """
    path = lanes_path(hub)
    if not path.exists():
        return None
    return load_registry(path)


def _roster_aliases(identifier: str, hub: Optional[Path]) -> list[str]:
    """The other names the roster knows this person by (id <-> display name).

    ``packs/engine_policy.yaml`` references an employee by roster **id** (``sol-reyes``)
    because an id is stable; ``packs/isolation_lanes.yaml`` catalogues them by **display
    name** (``Marisol "Sol" Reyes``) because a lane is authored for a person. Both choices
    are defensible. What is not defensible is that a mismatch between them resolved
    silently to :data:`UNPLACED_LANE`, which is indistinguishable from "this persona has
    no lane" — and that is exactly how a provisioned WSL2 lane looked absent for the whole
    2026-08-01 away run, collapsing a three-engine portfolio to one.

    Resolving through the roster keeps the fix at this seam. The lane catalog is immutable
    per ``registry_version`` by its own charter, so widening it to carry both spellings
    would mean a version bump and sign-off to paper over a lookup bug.
    """
    try:
        from omli.employees.roster import load_roster

        roster = load_roster(hub)
    except Exception:  # noqa: BLE001 - no roster is not an error, just no aliases
        return []
    out: list[str] = []
    for emp in roster.values():
        if identifier in (emp.id, emp.name):
            out += [emp.id, emp.name]
    return [a for a in out if a and a != identifier]


def resolve_lane_explained(employee: str, *, hub: Optional[Path] = None,
                           registry: Optional[LaneRegistry] = None
                           ) -> tuple[IsolationLane, str]:
    """``(lane, reason)`` — the lane, and WHY when it is the fail-closed fallback.

    :data:`UNPLACED_LANE` is deliberately indistinguishable from a real placement decision,
    which is correct for safety and actively harmful for truth: "this persona has no lane"
    and "I could not tell whether this persona has a lane" are different facts, and
    collapsing them manufactures confident false negatives.

    One did real damage. On 2026-08-06 a lookup returned UNPLACED_LANE because two packs
    spelled the same persona differently; that was reported as "no isolation lane is
    provisioned", written into an issue, a PR and a design note — while the `omli-sol` WSL2
    distro had been running the whole time. A one-second `wsl -l -v` would have falsified
    it. Nothing forced the question, because the sentinel carried no reason.

    ``reason`` is empty when the lane is a genuine placement. Anything else is a caller's
    obligation to repeat verbatim rather than paraphrase as "no lane".
    """
    reg = registry if registry is not None else load_lanes(hub)
    if reg is None:
        return UNPLACED_LANE, f"no lane catalog at {lanes_path(hub)}"
    lane = reg.for_employee(employee)
    if lane is not None:
        return lane, ""
    aliases = _roster_aliases(employee, hub)
    for alias in aliases:
        lane = reg.for_employee(alias)
        if lane is not None:
            return lane, ""
    tried = ", ".join(repr(a) for a in [employee, *aliases])
    return UNPLACED_LANE, (
        f"the catalog lists no lane for {tried}. This means the CATALOG has no entry — it "
        f"is not evidence about whether a distro exists. Check the substrate directly "
        f"(e.g. `wsl -l -v`) before reporting that no lane is provisioned."
    )


def resolve_lane(employee: str, *, hub: Optional[Path] = None,
                 registry: Optional[LaneRegistry] = None) -> IsolationLane:
    """The lane that governs this persona's spawns; unplaced -> :data:`UNPLACED_LANE`.

    ``employee`` may be either the roster id or the display name — the two packs that name
    personas disagree about which to use, so both resolve here rather than failing closed
    on a spelling difference.

    Use :func:`resolve_lane_explained` when you intend to REPORT the outcome; this form
    drops the reason, and a bare sentinel is what turned a lookup miss into a false claim
    about the world.

    Pass ``registry`` to resolve against an already-loaded catalog (tests, batch
    callers); otherwise the hub's ``packs/isolation_lanes.yaml`` is consulted.
    """
    return resolve_lane_explained(employee, hub=hub, registry=registry)[0]


def lane_capped_ceiling(dossier_ceiling: str, lane: IsolationLane) -> str:
    """The effective ceiling: the dossier's, but never above the lane's."""
    return clamp_autonomy(dossier_ceiling, lane.autonomy_ceiling)
