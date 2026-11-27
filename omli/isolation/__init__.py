"""Isolation lanes — the catalog of execution substrates an engine may run in.

A lane answers WHERE an employee's engine runs: the bare host (the engine's own built-in
sandbox) or an external sandbox we provision (WSL2 today, docker later). The catalog is data
(``packs/isolation_lanes.yaml``); this package is the generic reader + validator, and names no
lane, employee, or distro itself (Primitive 1).

Pairs with ``omli/engines/environment.py`` (which reports the substrate a process is ACTUALLY
in) and ``omli/engines/autonomy.py`` (which refuses ``full`` outside one). This package is the
authoring-time half: it refuses to even describe a lane that those two would reject at runtime.

Dry-run:  ``python -m omli.isolation``
"""

from omli.isolation.resolve import (
    UNPLACED_LANE,
    lane_capped_ceiling,
    lanes_path,
    load_lanes,
    resolve_lane,
    resolve_lane_explained,
)
from omli.isolation.schema import (
    ISOLATION_KINDS,
    LANE_STATUSES,
    NETWORK_MODES,
    BaseImage,
    Distro,
    IsolationLane,
    LaneError,
    LaneMetadata,
    LaneRegistry,
    load_registry,
    parse_registry,
)

__all__ = [
    "ISOLATION_KINDS",
    "LANE_STATUSES",
    "NETWORK_MODES",
    "UNPLACED_LANE",
    "BaseImage",
    "Distro",
    "IsolationLane",
    "LaneError",
    "LaneMetadata",
    "LaneRegistry",
    "lane_capped_ceiling",
    "lanes_path",
    "load_lanes",
    "load_registry",
    "parse_registry",
    "resolve_lane",
]
