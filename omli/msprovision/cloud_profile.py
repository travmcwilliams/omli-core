"""Sovereign-cloud profile loader — commercial | gcc | gcch as pack data (P1).

Endpoint hosts, sign-in authority, Graph host, and feature-gap flags live here as
immutable pack data (`packs/ms_cloud_profile.*.yaml`). Mechanism only: no cloud
``if`` branches in emitters or agents; callers select a ``cloud_id`` and read fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import urlparse

import yaml

_STATUSES = ("draft", "staging", "production", "deprecated")
CLOUD_IDS = ("commercial", "gcc", "gcch")


@dataclass(frozen=True)
class CloudEndpoints:
    """One national-cloud endpoint set."""

    cloud_id: str
    label: str
    signin_authority: str
    graph_host: str
    dataverse_host_suffixes: Tuple[str, ...]
    features: Mapping[str, bool]

    def host_allowed(self, host: str) -> bool:
        """True when *host* (no scheme) matches a configured Dataverse suffix."""
        h = (host or "").strip().lower().rstrip(".")
        if not h:
            return False
        for suffix in self.dataverse_host_suffixes:
            s = suffix.lower()
            if h == s.lstrip(".") or h.endswith(s if s.startswith(".") else f".{s}"):
                return True
        return False

    def url_allowed(self, url: str) -> bool:
        """True when the URL's host is allowed for this cloud's Dataverse surface."""
        parsed = urlparse(url if "://" in url else f"https://{url}")
        return self.host_allowed(parsed.hostname or "")


@dataclass(frozen=True)
class MsCloudProfilePack:
    """The whole cloud-profile pack, immutable per version."""

    pack_id: str
    pack_version: str
    status: str
    clouds: Mapping[str, CloudEndpoints]

    def get(self, cloud_id: str) -> CloudEndpoints:
        try:
            return self.clouds[cloud_id]
        except KeyError as exc:
            raise KeyError(
                f"cloud_id {cloud_id!r} not in pack; known: {sorted(self.clouds)}"
            ) from exc

    def require(self, cloud_id: str) -> CloudEndpoints:
        """Fail closed if cloud_id is missing or not one of the known sovereign ids."""
        if cloud_id not in CLOUD_IDS:
            raise ValueError(f"cloud_id must be one of {CLOUD_IDS}, got {cloud_id!r}")
        return self.get(cloud_id)


def _parse_cloud(cloud_id: str, data: Mapping[str, Any]) -> CloudEndpoints:
    if not isinstance(data, dict):
        raise ValueError(f"cloud {cloud_id!r} must be a mapping")
    for key in ("signin_authority", "graph_host", "dataverse_host_suffixes"):
        if key not in data:
            raise ValueError(f"cloud {cloud_id!r} missing required key {key!r}")
    suffixes = data["dataverse_host_suffixes"]
    if not isinstance(suffixes, (list, tuple)) or not suffixes:
        raise ValueError(f"cloud {cloud_id!r}: dataverse_host_suffixes must be a non-empty list")
    features = data.get("features") or {}
    if not isinstance(features, dict):
        raise ValueError(f"cloud {cloud_id!r}: features must be a mapping when present")
    return CloudEndpoints(
        cloud_id=cloud_id,
        label=str(data.get("label") or cloud_id),
        signin_authority=str(data["signin_authority"]).rstrip("/"),
        graph_host=str(data["graph_host"]).strip().lower(),
        dataverse_host_suffixes=tuple(str(s) for s in suffixes),
        features=MappingProxyType({str(k): bool(v) for k, v in features.items()}),
    )


def load_cloud_profile(path: str | Path) -> MsCloudProfilePack:
    """Load and validate a cloud-profile pack from YAML. Loud on any gap."""
    data: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"cloud profile file {path} must contain a mapping at top level")
    meta = data.get("metadata")
    if not isinstance(meta, dict):
        raise ValueError(f"cloud profile {path} missing 'metadata' block")
    for key in ("pack_id", "pack_version", "status"):
        if key not in meta:
            raise ValueError(f"cloud profile {path} metadata missing required key: {key}")
    status = str(meta["status"])
    if status not in _STATUSES:
        raise ValueError(f"cloud profile status must be one of {_STATUSES}")
    clouds_raw = data.get("clouds")
    if not isinstance(clouds_raw, dict) or not clouds_raw:
        raise ValueError(f"cloud profile {path} missing non-empty 'clouds' mapping")
    clouds = {str(cid): _parse_cloud(str(cid), block) for cid, block in clouds_raw.items()}
    # Required sovereign set — a pack that omits gcch cannot claim GCC High readiness.
    missing = [c for c in CLOUD_IDS if c not in clouds]
    if missing:
        raise ValueError(
            f"cloud profile {path} must define commercial, gcc, and gcch; missing {missing}"
        )
    return MsCloudProfilePack(
        pack_id=str(meta["pack_id"]),
        pack_version=str(meta["pack_version"]),
        status=status,
        clouds=MappingProxyType(clouds),
    )


def default_cloud_profile_path() -> Path:
    """Repo-relative example pack path (callers may override)."""
    return Path(__file__).resolve().parents[2] / "packs" / "ms_cloud_profile.example.yaml"


def load_default_cloud_profile() -> MsCloudProfilePack:
    return load_cloud_profile(default_cloud_profile_path())


def assert_identifier_matches_cloud(
    identifier: str,
    cloud_id: str,
    pack: Optional[MsCloudProfilePack] = None,
) -> None:
    """Raise ValueError when a Dataverse org URL does not belong to *cloud_id*."""
    pack = pack or load_default_cloud_profile()
    cloud = pack.require(cloud_id)
    if not cloud.url_allowed(identifier):
        raise ValueError(
            f"identifier {identifier!r} is not a {cloud_id!r} Dataverse host "
            f"(allowed suffixes: {list(cloud.dataverse_host_suffixes)})"
        )
