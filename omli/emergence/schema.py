"""Observatory policy — the measuring stick, read from data and validated loudly.

``packs/emergence_observatory.yaml`` owns every window size, threshold, and cap; this
module is the generic reader (Primitive 1: no number here, only the structural vocabulary
the reducer implements).

Fail closed: an absent or malformed policy raises :class:`PolicyError` rather than
degrading to a default. A silently-defaulted threshold would let a run label a motif
"stable" under a rule nobody reviewed — the whole point of putting the cutoffs in a
reviewed, versioned pack.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from omli.artifacts.schema import ARTIFACT_KINDS

# The structural motif families the reducer knows how to extract. Architecture, not domain:
# they name shapes of OMLi's own chain/event machinery. The pack selects and parameterises
# them; it can never invent a family the core has no extractor for.
MOTIF_FAMILIES: tuple[str, ...] = ("chain", "handoff", "event")

# How a handoff edge (and a chain path's producer) names its endpoint.
#
# ``provenance.agent`` is a *class* name, and under Primitive 1 the platform is one shared
# core configured by many packs — so the base class is literally ``Agent`` and every
# pack-configured role that runs through it stamps the same string. An agent-only signature
# therefore collapses distinct roles into one self-edge and under-reports the interaction
# graph. ``agent_pack`` resolves the endpoint the way the architecture actually separates
# roles: by the pack applied. Which one to use is a measurement judgement, so the pack picks.
HANDOFF_IDENTITIES: tuple[str, ...] = ("agent", "agent_pack")

# Window granularities the collector can bucket by.
WINDOW_GRANULARITIES: tuple[str, ...] = ("day",)

# Lifecycle a policy version moves through (same ladder as every other registry here).
POLICY_STATUSES: tuple[str, ...] = ("draft", "staging", "production", "deprecated")


class PolicyError(ValueError):
    """A policy file that cannot be trusted to classify anything."""


def _require(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data:
        raise PolicyError(f"{where}: missing required key {key!r}")
    return data[key]


def _positive_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PolicyError(f"{where}: expected a positive integer, got {value!r}")
    return value


def _fraction(value: Any, where: str, *, upper: Optional[float] = 1.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"{where}: expected a number, got {value!r}")
    number = float(value)
    if number < 0 or (upper is not None and number > upper):
        bound = "0..1" if upper == 1.0 else f"0..{upper}"
        raise PolicyError(f"{where}: expected {bound}, got {number}")
    return number


@dataclass(frozen=True)
class PolicyMetadata:
    policy_id: str
    policy_version: str
    status: str
    authored_at: str = ""
    authored_by: str = ""


@dataclass(frozen=True)
class WindowSpec:
    granularity: str
    lookback: int
    max_rows_per_window: int


@dataclass(frozen=True)
class MotifSpec:
    """One enabled motif family plus its extractor parameters."""

    family: str
    enabled: bool
    ngram: int = 3
    max_depth: int = 12
    max_paths_per_root: int = 64
    # How to name a producer/endpoint (see HANDOFF_IDENTITIES).
    identity: str = "agent"
    # Artifact kinds a chain path must contain to count as complete. Empty = the policy
    # makes no completeness claim, and the reducer reports none — it never invents one.
    requires: tuple[str, ...] = ()


@dataclass(frozen=True)
class Thresholds:
    min_support: int
    min_windows: int
    min_coverage: float
    max_variation: float
    trend_delta: float


@dataclass(frozen=True)
class ReflectionSpec:
    max_lessons: int
    max_refs_per_lesson: int


@dataclass(frozen=True)
class ObservatoryPolicy:
    metadata: PolicyMetadata
    window: WindowSpec
    motifs: tuple[MotifSpec, ...]
    thresholds: Thresholds
    reflection: ReflectionSpec

    def motif(self, family: str) -> Optional[MotifSpec]:
        """The enabled spec for `family`, or None when the pack switched it off."""
        for spec in self.motifs:
            if spec.family == family and spec.enabled:
                return spec
        return None

    @property
    def enabled_families(self) -> tuple[str, ...]:
        return tuple(m.family for m in self.motifs if m.enabled)

    @property
    def ref(self) -> str:
        return f"{self.metadata.policy_id}@{self.metadata.policy_version}"


def _parse_metadata(data: Mapping[str, Any]) -> PolicyMetadata:
    where = "metadata"
    status = str(_require(data, "status", where))
    if status not in POLICY_STATUSES:
        raise PolicyError(f"{where}: unknown status {status!r}; expected {POLICY_STATUSES}")
    return PolicyMetadata(
        policy_id=str(_require(data, "policy_id", where)),
        policy_version=str(_require(data, "policy_version", where)),
        status=status,
        authored_at=str(data.get("authored_at", "")),
        authored_by=str(data.get("authored_by", "")),
    )


def _parse_window(data: Mapping[str, Any]) -> WindowSpec:
    where = "window"
    granularity = str(_require(data, "granularity", where))
    if granularity not in WINDOW_GRANULARITIES:
        raise PolicyError(
            f"{where}: unsupported granularity {granularity!r}; "
            f"expected one of {WINDOW_GRANULARITIES}"
        )
    lookback = _positive_int(_require(data, "lookback", where), f"{where}.lookback")
    return WindowSpec(
        granularity=granularity,
        lookback=lookback,
        max_rows_per_window=_positive_int(
            _require(data, "max_rows_per_window", where), f"{where}.max_rows_per_window"),
    )


def _kinds(value: Any, where: str) -> tuple[str, ...]:
    """A list of real artifact kinds. An unknown kind is a typo that would silently
    mark every path incomplete, so it is refused rather than ignored."""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise PolicyError(f"{where}: expected a list of artifact kinds, "
                          f"got {type(value).__name__}")
    out: list[str] = []
    for item in value:
        kind = str(item)
        if kind not in ARTIFACT_KINDS:
            raise PolicyError(f"{where}: unknown artifact kind {kind!r}; "
                              f"expected one of {ARTIFACT_KINDS}")
        out.append(kind)
    return tuple(out)


def _parse_motifs(rows: Any) -> tuple[MotifSpec, ...]:
    if not isinstance(rows, list) or not rows:
        raise PolicyError("motifs: expected a non-empty list of motif families")
    out: list[MotifSpec] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        where = f"motifs[{index}]"
        if not isinstance(row, Mapping):
            raise PolicyError(f"{where}: expected a mapping, got {type(row).__name__}")
        family = str(_require(row, "family", where))
        if family not in MOTIF_FAMILIES:
            raise PolicyError(
                f"{where}: unknown motif family {family!r}; the core implements "
                f"{MOTIF_FAMILIES} — extend the reducer before naming a new one")
        if family in seen:
            raise PolicyError(f"{where}: duplicate motif family {family!r}")
        seen.add(family)
        identity = str(row.get("identity", "agent"))
        if identity not in HANDOFF_IDENTITIES:
            raise PolicyError(
                f"{where}: unknown identity {identity!r}; expected {HANDOFF_IDENTITIES}")
        out.append(MotifSpec(
            family=family,
            enabled=bool(row.get("enabled", True)),
            ngram=_positive_int(row.get("ngram", 3), f"{where}.ngram"),
            max_depth=_positive_int(row.get("max_depth", 12), f"{where}.max_depth"),
            max_paths_per_root=_positive_int(
                row.get("max_paths_per_root", 64), f"{where}.max_paths_per_root"),
            identity=identity,
            requires=_kinds(row.get("requires", ()), f"{where}.requires"),
        ))
    if not any(spec.enabled for spec in out):
        raise PolicyError("motifs: every family is disabled; the policy would observe nothing")
    return tuple(out)


def _parse_thresholds(data: Mapping[str, Any]) -> Thresholds:
    where = "thresholds"
    return Thresholds(
        min_support=_positive_int(_require(data, "min_support", where), f"{where}.min_support"),
        min_windows=_positive_int(_require(data, "min_windows", where), f"{where}.min_windows"),
        min_coverage=_fraction(_require(data, "min_coverage", where), f"{where}.min_coverage"),
        # A coefficient of variation is unbounded above, so only the floor is checked.
        max_variation=_fraction(
            _require(data, "max_variation", where), f"{where}.max_variation", upper=None),
        trend_delta=_fraction(
            _require(data, "trend_delta", where), f"{where}.trend_delta", upper=None),
    )


def _parse_reflection(data: Mapping[str, Any]) -> ReflectionSpec:
    where = "reflection"
    return ReflectionSpec(
        max_lessons=_positive_int(_require(data, "max_lessons", where), f"{where}.max_lessons"),
        max_refs_per_lesson=_positive_int(
            _require(data, "max_refs_per_lesson", where), f"{where}.max_refs_per_lesson"),
    )


def parse_policy(data: Mapping[str, Any]) -> ObservatoryPolicy:
    """Validate an already-loaded policy mapping. Raises PolicyError on anything unusable."""
    if not isinstance(data, Mapping):
        raise PolicyError(f"policy: expected a mapping, got {type(data).__name__}")
    metadata = _parse_metadata(_as_mapping(_require(data, "metadata", "policy"), "metadata"))
    window = _parse_window(_as_mapping(_require(data, "window", "policy"), "window"))
    motifs = _parse_motifs(_require(data, "motifs", "policy"))
    thresholds = _parse_thresholds(
        _as_mapping(_require(data, "thresholds", "policy"), "thresholds"))
    reflection = _parse_reflection(
        _as_mapping(_require(data, "reflection", "policy"), "reflection"))
    if window.lookback < thresholds.min_windows:
        raise PolicyError(
            f"window.lookback ({window.lookback}) is below thresholds.min_windows "
            f"({thresholds.min_windows}): no motif could ever qualify")
    return ObservatoryPolicy(
        metadata=metadata, window=window, motifs=motifs,
        thresholds=thresholds, reflection=reflection)


def _as_mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PolicyError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def load_policy(path: str | Path) -> ObservatoryPolicy:
    """Read + validate a policy file. Missing file is an error, not a default."""
    policy_path = Path(path)
    if not policy_path.exists():
        raise PolicyError(
            f"no observatory policy at {policy_path}; refusing to classify patterns "
            f"against unreviewed defaults")
    try:
        data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # noqa: PERF203 - re-raise as the package's own error
        raise PolicyError(f"{policy_path}: unparseable YAML: {exc}") from exc
    return parse_policy(data or {})
