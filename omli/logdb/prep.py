"""Embedding prep — turn database records into a clean, chunked, deduplicated corpus.

Preprocessing before any model sees the text:

1. **normalize** — collapse whitespace, strip control characters;
2. **filter** — drop records whose text is too short to embed meaningfully;
3. **dedup** — identical normalized texts are embedded once (logs repeat themselves);
4. **chunk** — long texts split on word boundaries with overlap, so one giant payload
   doesn't become one useless vector.

The corpus is JSONL (``var/logdb_corpus.jsonl``) with one row per chunk, carrying the
metadata (source, project, kind, ts) that becomes the vector row's filterable fields.
``embed_corpus`` feeds it through the existing ``omli.vectors`` seam (HashingEmbedder
offline by default, Ollama for real vectors) into a ``VectorIndex`` — the same row shape
as ``var/vectors.jsonl``, so everything downstream of the index just works.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List

from omli.logdb.db import LogDB

_WS = re.compile(r"\s+")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(text: str) -> str:
    return _WS.sub(" ", _CTRL.sub(" ", text)).strip()


def chunk_text(text: str, max_chars: int = 1600, overlap: int = 200) -> List[str]:
    """Split on word boundaries into <= max_chars pieces with overlap between them.

    A spaceless run longer than max_chars (base64, minified blobs) has no word boundary
    to split on — it is hard-split so no chunk can ever exceed the cap.
    """
    if len(text) <= max_chars:
        return [text]
    words: List[str] = []
    for w in text.split(" "):
        while len(w) > max_chars:
            words.append(w[:max_chars])
            w = w[max_chars:]
        words.append(w)
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for w in words:
        if cur_len + len(w) + 1 > max_chars and cur:
            chunks.append(" ".join(cur))
            # carry the tail back as overlap so no phrase is cut in half silently
            tail: List[str] = []
            tail_len = 0
            for tw in reversed(cur):
                if tail_len + len(tw) + 1 > overlap:
                    break
                tail.insert(0, tw)
                tail_len += len(tw) + 1
            cur, cur_len = tail, tail_len
        cur.append(w)
        cur_len += len(w) + 1
    if cur:
        chunks.append(" ".join(cur))
    return chunks


@dataclass
class PrepReport:
    records_in: int = 0
    too_short: int = 0
    duplicates: int = 0
    chunks_out: int = 0


def build_corpus(db: LogDB, out_path: str | Path, min_chars: int = 12,
                 max_chars: int = 1600, overlap: int = 200) -> PrepReport:
    """Write the embedding-ready corpus JSONL from the database. Returns counts."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    report = PrepReport()
    seen: Dict[str, str] = {}   # text hash -> first chunk_id

    with out.open("w", encoding="utf-8") as fh:
        for row in db.iter_texts(min_chars=1):
            report.records_in += 1
            text = clean_text(row["text"])
            if len(text) < min_chars:
                report.too_short += 1
                continue
            # Merge the typed columns + facets JSON into one flat dict — the filterable
            # axes (event, model, cost) a training-set export slices the corpus by.
            try:
                facets = json.loads(row["facets"] or "{}")
            except (ValueError, TypeError):
                facets = {}
            for key in ("event", "model", "ms", "in_tok", "out_tok"):
                if row[key] is not None:
                    facets[key] = row[key]
            # prefix with metadata words so kind/project are part of the embedding
            header = " ".join(x for x in (row["project"], row["kind"]) if x)
            for i, chunk in enumerate(chunk_text(text, max_chars, overlap)):
                body = (header + ": " + chunk) if header else chunk
                text_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if text_hash in seen:
                    report.duplicates += 1
                    continue
                chunk_id = f"{row['record_id'][:24]}-{i}"
                seen[text_hash] = chunk_id
                fh.write(json.dumps({
                    "chunk_id": chunk_id,
                    "content_id": text_hash,
                    "record_id": row["record_id"],
                    "source": row["source"],
                    "project": row["project"] or "",
                    "kind": row["kind"] or "",
                    "ts": row["ts"],
                    "facets": facets,
                    "chunk_index": i,
                    "n_chars": len(body),
                    "text": body,
                }, ensure_ascii=False) + "\n")
                report.chunks_out += 1
    return report


def iter_corpus(path: str | Path) -> Iterable[dict]:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            yield json.loads(line)


def embed_corpus(
    corpus_path: str | Path,
    index_path: str | Path,
    embedder,
    *,
    on_error=None,
    checkpoint_every: int = 500,
) -> int:
    """Embed corpus chunks into a VectorIndex (idempotent by content_id).

    Never fatal (same discipline as ingest's bad lines): a chunk whose embedding
    call raises is skipped — reported through ``on_error(row, exc)`` if given —
    and the index is checkpointed every ``checkpoint_every`` additions, so a
    crash or kill loses bounded work and a re-run resumes where it left off.
    """
    from omli.vectors.sqlite_index import make_index
    idx = make_index(index_path)     # .sqlite/.db -> durable SQLite backend, else JSONL
    added = 0
    for row in iter_corpus(corpus_path):
        if idx.has(row["content_id"]):
            continue
        if not str(row.get("text") or "").strip():
            continue                           # blank chunk: nothing to embed, not an error
        try:
            vector = embedder.embed_one(row["text"])
        except Exception as exc:                    # backend hiccup: skip, never die
            if on_error is not None:
                on_error(row, exc)
            continue
        idx.add(
            content_id=row["content_id"],
            artifact_id=row["record_id"],
            kind=f"log:{row['source']}",
            project=row["project"],
            vector=vector,
            preview=row["text"][:160],
            embedder=embedder.name,
            meta={"facets": row.get("facets") or {}, "ts": row.get("ts")},
        )
        added += 1
        if checkpoint_every and added % checkpoint_every == 0:
            idx.save(index_path)
    idx.save(index_path)
    return added
