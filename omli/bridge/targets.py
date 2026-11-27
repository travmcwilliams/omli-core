"""Load the bridge target registry (data) — the only place a target is named.

Generic core (Primitive 1): this module reads a YAML mapping of target name -> how to
invoke it. No target/vertical name is hard-coded here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import yaml

# omli/bridge/targets.py -> parents[2] == repo root (the checkout folder)
_OMLI_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TARGETS_PATH = _OMLI_ROOT / "packs" / "bridge_targets.yaml"


_META_REQUIRED = ("pack_id", "pack_version", "status")
_TARGET_REQUIRED = ("cwd", "argv")


def _validate(data: Mapping[str, Any], where: Path) -> None:
    """Fail loud if the bridge-targets pack is missing metadata or a target is malformed."""
    meta = data.get("metadata")
    if not isinstance(meta, Mapping):
        raise ValueError(f"{where}: missing 'metadata' mapping (pack_id/pack_version/status)")
    missing = [k for k in _META_REQUIRED if k not in meta]
    if missing:
        raise ValueError(f"{where}: metadata missing {', '.join(missing)}")
    targets = data.get("targets")
    if not isinstance(targets, Mapping) or not targets:
        raise ValueError(f"{where}: needs at least one target under 'targets'")
    for name, cfg in targets.items():
        if not isinstance(cfg, Mapping):
            raise ValueError(f"{where}: target {name!r} must be a mapping")
        bad = [k for k in _TARGET_REQUIRED if k not in cfg]
        if bad:
            raise ValueError(f"{where}: target {name!r} missing {', '.join(bad)}")


def load_targets(path: str | Path | None = None) -> dict[str, Mapping[str, Any]]:
    """Return {target_name: target_config}. Empty dict if the file is absent; validated if present."""
    p = Path(path) if path else DEFAULT_TARGETS_PATH
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    _validate(data, p)
    return dict(data.get("targets") or {})
