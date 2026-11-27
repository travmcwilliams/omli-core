"""Pipeline config — read ``packs/logdb.yaml``; degrade to offline defaults without it.

The embedding model is named HERE (data), never in core code (HARD CONSTRAINT #1). With no
pack file present the pipeline still runs, on the deterministic offline HashingEmbedder —
same discipline as the rest of the vector layer. Environment overrides exist for ops:
OMLI_LOG_EMBEDDER / OMLI_LOG_EMBED_MODEL (and OMLI_LOG_EMBED=0 disables the stage).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class PipelineConfig:
    embedder: str = "hashing"
    model: Optional[str] = None
    host: str = "http://127.0.0.1:11434"
    min_chars: int = 12
    max_chars: int = 1600
    overlap: int = 200
    exclude_sources: tuple = ("runtime/",)
    batch_records: int = 500
    transcripts: bool = True

    @property
    def embedder_name(self) -> str:
        """The name vectors are stamped/filtered with (mixing embedders = garbage cosine)."""
        return f"ollama:{self.model}" if self.embedder == "ollama" else "hashing-v1-d256"


@dataclass(frozen=True)
class RetentionPolicy:
    """Projection retention (packs/logdb.yaml `retention:`). Raw JSONL is untouched —
    this only governs how long the SQLite projection keeps full-resolution rows.
    ``runtime_raw_days: 0`` disables compaction entirely."""

    runtime_raw_days: int = 3


def load_retention(hub: Path) -> RetentionPolicy:
    """The pack's retention section; defaults if absent. OMLI_LOG_RETENTION_DAYS
    overrides for ops (0 disables)."""
    data: dict = {}
    pack = hub / "packs" / "logdb.yaml"
    if pack.exists():
        try:
            import yaml
            loaded = yaml.safe_load(pack.read_text(encoding="utf-8")) or {}
            data = loaded.get("retention") or {}
        except Exception:
            data = {}
    env = os.environ.get("OMLI_LOG_RETENTION_DAYS")
    days = int(env) if env is not None else int(data.get("runtime_raw_days", 3))
    return RetentionPolicy(runtime_raw_days=max(0, days))


def load_config(hub: Path) -> PipelineConfig:
    """The pack's embedding section, with env overrides; defaults if absent/unreadable."""
    data: dict = {}
    pack = hub / "packs" / "logdb.yaml"
    if pack.exists():
        try:
            import yaml
            loaded = yaml.safe_load(pack.read_text(encoding="utf-8")) or {}
            data = loaded.get("embedding") or {}
        except Exception:
            data = {}

    embedder = os.environ.get("OMLI_LOG_EMBEDDER") or data.get("embedder") or "hashing"
    model = os.environ.get("OMLI_LOG_EMBED_MODEL") or data.get("model")
    if embedder == "ollama" and not model:
        embedder = "hashing"   # a model id is config, not a guess — fall back offline
    return PipelineConfig(
        embedder=embedder,
        model=model,
        host=data.get("host") or "http://127.0.0.1:11434",
        min_chars=int(data.get("min_chars") or 12),
        max_chars=int(data.get("max_chars") or 1600),
        overlap=int(data.get("overlap") or 200),
        exclude_sources=tuple(data.get("exclude_sources") or ("runtime/",)),
        batch_records=int(data.get("batch_records") or 500),
        transcripts=bool(data.get("transcripts", True)),
    )
