"""Vector index — a content-hash-keyed, integrity-gated projection of the artifact store.

Step c of the memory roadmap: embed the immutable artifact chain (keyed by
`integrity.content_id`) into a small local vector store for retrieval. Derived + read-only;
the artifact store stays the single source of truth. See `indexer.py` for how integrity
(a), context (b), and vectors (c) compose.
"""

from omli.vectors.embedder import HashingEmbedder, OllamaEmbedder, make_embedder
from omli.vectors.index import Hit, VectorIndex
from omli.vectors.indexer import (
    BuildResult,
    IntegrityError,
    build_index,
    query_index,
)

__all__ = [
    "HashingEmbedder",
    "OllamaEmbedder",
    "make_embedder",
    "Hit",
    "VectorIndex",
    "BuildResult",
    "IntegrityError",
    "build_index",
    "query_index",
]
