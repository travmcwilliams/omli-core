"""Log database — one queryable store over every operational log under ``var/``.

The hub accumulates JSONL logs with three row families (the artifact-log shape, the
activity shape, and assorted one-offs like lessons/retros/token_usage). This package
normalizes all of them into a single SQLite database (``var/logdb.sqlite``) so they can be
analyzed together, then prepares an embedding-ready corpus that feeds the existing
``omli.vectors`` layer.

Like the vector index, the database is a *derived projection* of the logs (Primitive 3),
never a second source of truth: every record is keyed by a content hash of its exact source
line, so ingestion is idempotent and re-runnable. The JSONL logs stay canonical; delete the
.sqlite file and rebuild at any time.

Batch pipeline: ``ingest`` (logs -> sqlite) -> ``stats`` (analysis) -> ``prep``
(clean/chunk/dedup -> corpus jsonl) -> ``embed`` (corpus -> JSONL VectorIndex).

As-we-go pipeline (what the server's collector runs continuously): ``collector`` ingests
var/ + session transcripts each interval, then ``pipeline.EmbedPipeline`` interprets the
new records (clean/chunk, same rules as prep) and embeds them straight into
``vector_store.VectorStore`` — a float32-blob vectors table inside logdb.sqlite, the
vector database. The embedder is named in ``packs/logdb.yaml``, never in code.
"""

from omli.logdb.db import LogDB
from omli.logdb.ingest import ingest
from omli.logdb.sources import discover_sources
from omli.logdb.transcripts import ingest_transcripts

__all__ = ["LogDB", "ingest", "discover_sources", "ingest_transcripts"]
