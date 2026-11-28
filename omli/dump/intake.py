"""Commit a human-reviewed dropped file into the artifact chain (Primitives 3 & 4).

The dump zone (``omli.dump.classify``) turns a dropped file into a 20-field entity stamp — a
SUGGESTION. This module is the second half: once a human has reviewed/edited that stamp on the
intake page, ``commit_document`` writes it as a durable ``CanonicalInput`` (a dropped document is
by definition "a normalized inbound item; the root of a chain"). No model runs here, so there is
no gate sandwich — this is pure, deterministic normalization, exactly like ``omli.ingest``.

Idempotent by construction: the source ref is the file's content hash, so re-committing the same
bytes is a no-op ("did we already ingest this?" is answered by the store — Primitive 3). The
stamp is the human-approved one; the model is never the last decision-maker (Primitive 5).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from omli.artifacts import Artifact, ArtifactStore, Provenance, new_artifact

_AGENT = "DumpIntake"
_PACK = "entity_schema"
_DEFAULT_STORE = "var/artifacts.jsonl"


def source_ref_for_content(sha256: str) -> str:
    """The dedup key for an uploaded document: its content hash as a ``dump://`` URI."""
    return f"dump://sha256/{sha256}"


@dataclass(frozen=True)
class CommitResult:
    """Outcome of committing one dropped document into the chain."""

    source_ref: str
    deduped: bool                       # True -> the same bytes were already committed
    artifact: Optional[Artifact]        # the CanonicalInput root, or None when deduped


def commit_document(
    stamp: Mapping[str, Any],
    *,
    content_sha256: str,
    file_ref: str = "",
    store_path: str | Path = _DEFAULT_STORE,
    pack_version: str = "",
) -> CommitResult:
    """Write a human-reviewed stamp as a ``CanonicalInput``; a no-op if the bytes were seen.

    ``content_sha256`` keys idempotency; ``file_ref`` is the ``var/dump/…`` path the raw bytes
    were persisted to (empty for a metadata-only drop). ``pack_version`` stamps the entity-schema
    version into provenance (falls back to the stamp's own ``_provenance.schema_version``).
    """
    sha = str(content_sha256).strip()
    if not sha:
        raise ValueError("commit_document requires a non-empty content_sha256")

    store = ArtifactStore.from_log(store_path)          # rehydrate for source-ref dedup
    src = source_ref_for_content(sha)
    if store.has_source(src):
        return CommitResult(source_ref=src, deduped=True, artifact=None)

    prov_hint = stamp.get("_provenance") if isinstance(stamp, Mapping) else None
    version = pack_version or (
        str(prov_hint.get("schema_version", "")) if isinstance(prov_hint, Mapping) else ""
    ) or "unknown"

    payload = {
        "entity": {k: v for k, v in stamp.items() if not str(k).startswith("_")},
        "file_ref": file_ref,
        "content_sha256": sha,
        "source_ref": src,
        "classify_provenance": prov_hint if isinstance(prov_hint, Mapping) else {},
    }
    provenance = Provenance(
        agent=_AGENT, pack_name=_PACK, pack_version=version, source_refs=(src,)
    )
    artifact = store.write(new_artifact("CanonicalInput", payload, provenance))
    return CommitResult(source_ref=src, deduped=False, artifact=artifact)
