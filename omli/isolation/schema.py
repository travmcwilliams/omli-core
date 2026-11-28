"""IsolationLanes — validated, versioned catalog of execution substrates.

The ONLY place a lane (host / WSL2 distro / container) is named. Packs and the dispatch path
reference a lane by ``lane_id``; core never names one (Primitive 1). Immutable per
``registry_version``: changing isolation, network mode, or ceiling is a NEW version + human
sign-off, never an edit to a published one (Primitive 4).

Validation is hand-rolled and loud, matching ``omli/connections/schema.py`` and
``omli/models/registry.py`` (this repo has no zod). The structural invariants below are not
defaults that can flip — a lane violating one cannot be authored at all:

  * NO FULL ON THE HOST — a ``host`` lane may not carry the ``full`` ceiling. This is the
    config-layer twin of the spawn-time gate in ``omli/engines/autonomy.py``: the same rule,
    enforced one layer earlier, so a bad lane is refused at authoring rather than at 2am.
  * NO IMPLICIT EGRESS — a sandboxed lane declares ``network`` explicitly. ``allowlist`` MUST
    name a container-egress ``connection_id``; ``none`` MUST NOT name one.
  * WORKSPACE INSIDE THE DISTRO — a sandboxed workspace under /mnt/ is refused: it carries the
    9p I/O penalty and re-crosses the isolation boundary the lane just established.
  * NO UNPINNED BASE IMAGE — a distro's base names an exact rootfs by https url + sha256, never
    a moving label like "Ubuntu-24.04". A label is resolved by whoever answers the fetch; a
    hash is resolved by the bytes. The boundary a lane promises is only as trustworthy as the
    image under it, so the image is content-addressed and the provisioner fails closed on a
    mismatch (see scripts/provision_lane.ps1).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

import yaml

LANE_STATUSES = ("draft", "staging", "production", "deprecated")
# Must stay a superset of omli.engines.environment.CONTAINER_KINDS — a lane's isolation IS the
# container_kind the provisioned substrate reports back. test_isolation_lanes.py pins this.
ISOLATION_KINDS = ("host", "wsl2", "docker")
NETWORK_MODES = ("host", "none", "allowlist")

# The ceiling that runs with no permission gates — never grantable on the bare host.
SANDBOXED_ONLY_CEILING = "full"

_META_REQUIRED = ("registry_id", "registry_version", "authored_at", "authored_by", "status")
_LANE_REQUIRED = ("lane_id", "label", "isolation", "autonomy_ceiling", "network")
# Only a provisioned (non-host) lane owns a distro + workspace; a host lane has neither.
_SANDBOX_REQUIRED = ("distro", "workspace")
_DISTRO_REQUIRED = ("name", "base")
_BASE_REQUIRED = ("id", "url", "sha256")

_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class LaneError(ValueError):
    """Raised on any invalid isolation-lane catalog. Loud by design — never a silent default."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise LaneError(message)


@dataclass(frozen=True)
class LaneMetadata:
    registry_id: str
    registry_version: str
    authored_at: str
    authored_by: str
    status: str


@dataclass(frozen=True)
class BaseImage:
    """An exact rootfs tarball, addressed by content rather than by name.

    ``id`` is the human label used in reports; it carries no fetch semantics. ``url`` +
    ``sha256`` are the whole contract — the provisioner downloads the url, hashes the bytes,
    and refuses to import anything that does not match. If upstream rotates the image behind
    a moving ``current/`` pointer, that refusal is the alarm, not a bug to route around.
    """

    id: str
    url: str
    sha256: str


@dataclass(frozen=True)
class Distro:
    name: str
    base: BaseImage


@dataclass(frozen=True)
class IsolationLane:
    lane_id: str
    label: str
    isolation: str
    autonomy_ceiling: str
    network: str
    employees: Tuple[str, ...] = ()
    distro: Optional[Distro] = None
    workspace: Optional[str] = None
    egress_connection_id: Optional[str] = None
    toolchain: Tuple[str, ...] = ()

    @property
    def sandboxed(self) -> bool:
        """True when this lane is an external sandbox — the predicate ``full`` autonomy needs."""
        return self.isolation != "host"


@dataclass(frozen=True)
class LaneRegistry:
    metadata: LaneMetadata
    lanes: Tuple[IsolationLane, ...]

    def ids(self) -> Tuple[str, ...]:
        return tuple(lane.lane_id for lane in self.lanes)

    def get(self, lane_id: str) -> IsolationLane:
        for lane in self.lanes:
            if lane.lane_id == lane_id:
                return lane
        raise LaneError(f"unknown lane_id {lane_id!r}; known: {list(self.ids())}")

    def for_employee(self, employee: str) -> Optional[IsolationLane]:
        """The lane an employee runs in, or None if the catalog does not place them.

        None is a real answer the caller must handle — deliberately not a default-to-host, so a
        roster addition that nobody placed surfaces instead of silently landing on the host.
        """
        for lane in self.lanes:
            if employee in lane.employees:
                return lane
        return None


def _parse_metadata(data: Mapping[str, Any]) -> LaneMetadata:
    _require(isinstance(data, Mapping), "metadata must be a mapping")
    missing = [k for k in _META_REQUIRED if k not in data]
    _require(not missing, f"metadata missing {', '.join(missing)}")
    status = str(data["status"])
    _require(status in LANE_STATUSES, f"metadata.status must be one of {LANE_STATUSES}")
    return LaneMetadata(
        registry_id=str(data["registry_id"]),
        registry_version=str(data["registry_version"]),
        authored_at=str(data["authored_at"]),
        authored_by=str(data["authored_by"]),
        status=status,
    )


def _parse_base(data: Any, lane_id: str) -> BaseImage:
    # ── INVARIANT: no unpinned base image ───────────────────────────────────────────────
    # A bare string here used to be legal ("Ubuntu-24.04"). It is refused now, and the error
    # says so outright: that label meant "whatever the Microsoft Store hands us today", which
    # is neither reviewable before the fact nor reproducible after it.
    _require(
        isinstance(data, Mapping),
        f"lane {lane_id!r}: distro.base must be a mapping with {_BASE_REQUIRED} — a bare name "
        f"like 'Ubuntu-24.04' is refused: it pins nothing, and the lane's boundary is only as "
        f"trustworthy as the image under it. Give it a url + sha256.",
    )
    missing = [k for k in _BASE_REQUIRED if not data.get(k)]
    _require(not missing, f"lane {lane_id!r}: distro.base missing {', '.join(missing)}")

    url = str(data["url"])
    _require(
        url.startswith("https://"),
        f"lane {lane_id!r}: distro.base.url must be https (got {url!r}) — the sha256 catches a "
        f"tampered image, but only after we have already spent the round trip on plaintext.",
    )
    sha256 = str(data["sha256"]).strip().lower()
    _require(
        bool(_SHA256_RE.match(sha256)),
        f"lane {lane_id!r}: distro.base.sha256 must be 64 lowercase hex chars (got "
        f"{data['sha256']!r}) — a truncated or placeholder digest would verify nothing.",
    )
    return BaseImage(id=str(data["id"]), url=url, sha256=sha256)


def _parse_distro(data: Any, lane_id: str) -> Distro:
    _require(isinstance(data, Mapping), f"lane {lane_id!r}: distro must be a mapping")
    missing = [k for k in _DISTRO_REQUIRED if k not in data]
    _require(not missing, f"lane {lane_id!r}: distro missing {', '.join(missing)}")
    return Distro(name=str(data["name"]), base=_parse_base(data["base"], lane_id))


def _parse_lane(data: Mapping[str, Any]) -> IsolationLane:
    _require(isinstance(data, Mapping), "each lane must be a mapping")
    missing = [k for k in _LANE_REQUIRED if k not in data]
    _require(not missing, f"lane missing {', '.join(missing)}")

    lane_id = str(data["lane_id"])
    isolation = str(data["isolation"])
    _require(
        isolation in ISOLATION_KINDS,
        f"lane {lane_id!r}: isolation must be one of {ISOLATION_KINDS} (got {isolation!r})",
    )
    ceiling = str(data["autonomy_ceiling"])
    network = str(data["network"])
    _require(
        network in NETWORK_MODES,
        f"lane {lane_id!r}: network must be one of {NETWORK_MODES} (got {network!r})",
    )

    sandboxed = isolation != "host"
    egress = data.get("egress_connection_id")
    egress = str(egress) if egress else None

    # ── INVARIANT: no full autonomy on the bare host ────────────────────────────────────
    _require(
        not (ceiling == SANDBOXED_ONLY_CEILING and not sandboxed),
        f"lane {lane_id!r}: autonomy_ceiling {SANDBOXED_ONLY_CEILING!r} requires an external "
        f"sandbox — isolation is {isolation!r}. Full autonomy runs the engine with no "
        f"permission gates; give the lane a real sandbox or lower the ceiling.",
    )

    # ── INVARIANT: network mode matches the substrate, and egress is never implicit ─────
    if sandboxed:
        _require(
            network in ("none", "allowlist"),
            f"lane {lane_id!r}: a sandboxed lane must declare network 'none' or 'allowlist' "
            f"(got {network!r}) — 'host' networking would defeat the boundary.",
        )
        missing = [k for k in _SANDBOX_REQUIRED if not data.get(k)]
        _require(not missing, f"lane {lane_id!r}: sandboxed lane missing {', '.join(missing)}")
    else:
        _require(
            network == "host",
            f"lane {lane_id!r}: a host lane must declare network 'host' (got {network!r}) — "
            f"we do not own the host's egress boundary and must not imply that we do.",
        )
        _require(
            not data.get("distro") and not data.get("workspace"),
            f"lane {lane_id!r}: a host lane provisions nothing — it must not name a distro or "
            f"workspace.",
        )

    if network == "allowlist":
        _require(
            egress is not None,
            f"lane {lane_id!r}: network 'allowlist' must name an egress_connection_id — the "
            f"reviewed container-egress row its allowlist is provisioned from.",
        )
    else:
        _require(
            egress is None,
            f"lane {lane_id!r}: network {network!r} must not name an egress_connection_id "
            f"(got {egress!r}) — it would read as a boundary that is not enforced.",
        )

    workspace = str(data["workspace"]) if data.get("workspace") else None
    if workspace is not None:
        # ── INVARIANT: the workspace lives inside the distro filesystem ─────────────────
        _require(
            workspace.startswith("/") and not workspace.startswith("/mnt/"),
            f"lane {lane_id!r}: workspace {workspace!r} must be an absolute path inside the "
            f"distro fs, never under /mnt/ (that is the Windows drive: 9p I/O penalty, and it "
            f"re-crosses the isolation boundary this lane exists to create).",
        )

    employees = data.get("employees") or ()
    _require(isinstance(employees, (list, tuple)), f"lane {lane_id!r}: employees must be a list")
    toolchain = data.get("toolchain") or ()
    _require(isinstance(toolchain, (list, tuple)), f"lane {lane_id!r}: toolchain must be a list")

    return IsolationLane(
        lane_id=lane_id,
        label=str(data["label"]),
        isolation=isolation,
        autonomy_ceiling=ceiling,
        network=network,
        employees=tuple(str(e) for e in employees),
        distro=_parse_distro(data["distro"], lane_id) if data.get("distro") else None,
        workspace=workspace,
        egress_connection_id=egress,
        toolchain=tuple(str(t) for t in toolchain),
    )


def parse_registry(data: Mapping[str, Any]) -> LaneRegistry:
    """Validate an already-loaded catalog mapping. Raises LaneError on anything malformed."""
    _require(isinstance(data, Mapping), "isolation lane catalog must be a mapping")
    _require("metadata" in data, "catalog missing metadata")
    _require("lanes" in data, "catalog missing lanes")
    raw_lanes = data["lanes"]
    _require(isinstance(raw_lanes, list) and raw_lanes, "lanes must be a non-empty list")

    lanes = tuple(_parse_lane(entry) for entry in raw_lanes)
    seen: set[str] = set()
    for lane in lanes:
        _require(lane.lane_id not in seen, f"duplicate lane_id {lane.lane_id!r}")
        seen.add(lane.lane_id)

    # An employee in two lanes is ambiguous: the dispatch path would have to guess which
    # boundary applies. Refuse rather than pick.
    placed: dict[str, str] = {}
    for lane in lanes:
        for employee in lane.employees:
            prior = placed.get(employee)
            _require(
                prior is None,
                f"employee {employee!r} is placed in two lanes ({prior!r} and "
                f"{lane.lane_id!r}) — a lane assignment must be unambiguous.",
            )
            placed[employee] = lane.lane_id

    return LaneRegistry(metadata=_parse_metadata(data["metadata"]), lanes=lanes)


def load_registry(path: Path) -> LaneRegistry:
    """Load + validate an isolation lane catalog from disk."""
    with Path(path).open("r", encoding="utf-8") as handle:
        return parse_registry(yaml.safe_load(handle))
