"""Note embeddings — an Ollama embedder that degrades to a deterministic offline stub.

The requirements chose BOTH retrieval indexes from v1, which means notes need vectors.
Ollama's embeddings endpoint is not guaranteed on the dev box (the mind-map corpus is
lexical for exactly this reason), so `resolve_embedder` tries Ollama through the same
HTTP surface the model seam uses and falls back to a deterministic feature-hashing stub.

The stub is not a toy: hashing tokens into a fixed-dim bag-of-words vector yields real
cosine similarity for overlapping text, so semantic search is meaningful offline and in
tests — while a live Ollama embedder transparently upgrades quality when present.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.request
from typing import Callable, Sequence

from omli.models import floor

_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{1,}")
_STUB_DIM = 256
_STUB_NAME = f"hash-{_STUB_DIM}"
_OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
_OLLAMA_MODEL = os.environ.get("OMLI_NOTES_EMBED_MODEL", "nomic-embed-text")

Embedder = Callable[[str], Sequence[float]]


def _tokens(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "")]


def stub_embed(text: str) -> list[float]:
    """Deterministic feature-hashing embedding: token -> bucket, signed count, L2-normed."""
    vec = [0.0] * _STUB_DIM
    for tok in _tokens(text):
        h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
        bucket = h % _STUB_DIM
        sign = 1.0 if (h >> 8) & 1 else -1.0
        vec[bucket] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 0 else vec


def _ollama_embed(text: str) -> list[float]:
    # Floor gate, BEFORE-call only (non-empty input, size cap). No sensitivity value
    # reaches this call, so the local-only route check cannot run here; the output is a
    # vector, so the after-call (non-empty text) check does not apply.
    floor.check_pre([text], model_id=_OLLAMA_MODEL, provider_kind="local-ollama",
                    transport="notes._ollama_embed")
    payload = json.dumps({"model": _OLLAMA_MODEL, "prompt": text}).encode("utf-8")
    req = urllib.request.Request(f"{_OLLAMA_URL}/api/embeddings", data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:      # noqa: S310 (local host)
        data = json.loads(resp.read().decode("utf-8"))
    emb = data.get("embedding")
    if not isinstance(emb, list) or not emb:
        raise ValueError("ollama returned no embedding")
    return [float(x) for x in emb]


_DEFAULT: tuple[Embedder, str] | None = None


def default_embedder() -> tuple[Embedder, str]:
    """Process-memoized embedder — probe Ollama once, not on every index open."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = resolve_embedder()
    return _DEFAULT


def resolve_embedder(prefer_ollama: bool = True) -> tuple[Embedder, str]:
    """Return (embed_fn, embedder_name). Probes Ollama once; falls back to the stub.

    The name is stamped on every vector row so cosine is only ever compared within one
    embedder's rows (mixing embedders is meaningless — VectorStore enforces this too).
    """
    if prefer_ollama:
        try:
            probe = _ollama_embed("probe")
            dim = len(probe)
            return _ollama_embed, f"ollama:{_OLLAMA_MODEL}:{dim}"
        except Exception:
            pass                       # unreachable / not enabled -> deterministic stub
    return stub_embed, _STUB_NAME
