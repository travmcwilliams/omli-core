"""Resolve a dropped file to (Entity_Type default, handling mode) from pack data.

`packs/dump_filetypes.yaml` is the domain data (Primitive 1); this loader knows only the
generic rule shape. First matching rule wins; nothing matches -> the pack's `default`
(fail closed to metadata-only).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PACK = _ROOT / "packs" / "dump_filetypes.yaml"

_EXTRACT = "extract-text"
_METADATA = "metadata-only"


@dataclass(frozen=True)
class FileType:
    entity_type: str
    handling: str          # "extract-text" | "metadata-only"

    @property
    def extract(self) -> bool:
        return self.handling == _EXTRACT


def _ext_of(filename: str) -> str:
    return Path(filename or "").suffix.lstrip(".").lower()


def _rule_matches(match: Mapping[str, Any], ext: str, mime: str) -> bool:
    exts = [str(e).lower() for e in (match.get("ext") or [])]
    mimes = [str(m).lower() for m in (match.get("mime") or [])]
    prefix = str(match.get("mime_prefix") or "").lower()
    if ext and exts and ext in exts:
        return True
    if mime and mimes and mime in mimes:
        return True
    if prefix and mime and mime.startswith(prefix):
        return True
    return False


def load_filetypes(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else _DEFAULT_PACK
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "rules" not in data or "default" not in data:
        raise ValueError(f"dump filetypes pack {p}: needs 'rules' and 'default'")
    return data


def resolve(filename: str, mime: str = "", *, pack: dict[str, Any] | None = None) -> FileType:
    """Map a dropped file to its Entity_Type default + handling mode."""
    data = pack if pack is not None else load_filetypes()
    ext = _ext_of(filename)
    mime = (mime or "").split(";", 1)[0].strip().lower()
    for rule in data.get("rules", []):
        match = rule.get("match") or {}
        if _rule_matches(match, ext, mime):
            handling = str(rule.get("handling", _METADATA))
            return FileType(str(rule.get("entity_type", "Document")),
                            handling if handling in (_EXTRACT, _METADATA) else _METADATA)
    default = data.get("default", {})
    return FileType(str(default.get("entity_type", "Document")),
                    str(default.get("handling", _METADATA)))
