"""Ingestor — turn project entries into CanonicalInput roots (Project integration).

The Ingestor sits *upstream* of the Agent pipeline. A CanonicalInput is by definition
"a normalized inbound item; the root of a chain" — producing one calls no model, so
there is deliberately no gate sandwich here (gates wrap LLM calls; this is pure,
deterministic normalization). Downstream agents later run Spec -> ... -> OutcomeRecord
on these roots under their gates.

Idempotent by construction: each project is keyed by a `file://` source ref and skipped
if the store has already derived an artifact from it (Primitive 3 — the store answers
"did we ingest this already?").
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, List, Optional

from omli.artifacts import Artifact, ArtifactStore, Provenance, new_artifact
from omli.ingest.registry import ProjectEntry
from omli.ingest.scanner import scan_path

_AGENT = "Ingestor"


def source_ref_for(path: str | Path) -> str:
    """The dedup key for a project path: a normalized file:// URI."""
    normalized = str(Path(path)).replace("\\", "/")
    return "file:///" + normalized.lstrip("/")


class Ingestor:
    """Writes one CanonicalInput per active project; re-runs are no-ops for seen paths."""

    def __init__(
        self,
        store: ArtifactStore,
        *,
        pack_name: str = "projects",
        pack_version: str = "0.1.0",
    ) -> None:
        self._store = store
        self._pack_name = pack_name
        self._pack_version = pack_version

    def ingest_entry(self, entry: ProjectEntry) -> Optional[Artifact]:
        """Write a CanonicalInput for one entry, or None if already ingested/skipped."""
        if entry.skip:
            return None
        ref = source_ref_for(entry.path)
        if self._store.has_source(ref):
            return None  # idempotent: this source already has a chain
        scan = scan_path(entry.path)
        payload = {
            "project": entry.name,
            "path": str(Path(entry.path)),
            "source_ref": ref,
            **scan,
        }
        provenance = Provenance(
            agent=_AGENT,
            pack_name=self._pack_name,
            pack_version=self._pack_version,
            source_refs=(ref,),
        )
        return self._store.write(new_artifact("CanonicalInput", payload, provenance))

    def ingest(self, entries: Iterable[ProjectEntry]) -> List[Artifact]:
        """Ingest every active entry; returns only the newly written artifacts."""
        written: List[Artifact] = []
        for entry in entries:
            artifact = self.ingest_entry(entry)
            if artifact is not None:
                written.append(artifact)
        return written
