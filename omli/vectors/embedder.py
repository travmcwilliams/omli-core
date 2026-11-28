"""Embedders — turn artifact text into a vector, behind a swappable seam.

The default `HashingEmbedder` is deterministic, stdlib-only, and offline: it is a feature
hash, not a model, so it carries no weights, needs no network, and produces byte-identical
vectors across runs (the same discipline as the offline `ScriptedEchoProvider` on the chat
seam — real plumbing, reproducible stub). That keeps the whole vector layer runnable and
testable with zero dependencies (the repo deliberately has no numpy).

`OllamaEmbedder` is the real local option via Ollama's `/api/embeddings` (stdlib urllib,
injectable transport for tests). Its model id is passed in — named in config/registry, never
hardcoded in core (HARD CONSTRAINT #1). Wiring embedding models into the ModelRegistry
proper is the clean follow-up; until then the embedder is selected by `make_embedder`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import urllib.request
from typing import Callable, List, Optional, Sequence

from omli.models import floor

_TOKEN = re.compile(r"[A-Za-z0-9_]+")


class HashingEmbedder:
    """Deterministic feature-hashing embedder (offline, stdlib, no model)."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.name = f"hashing-v1-d{dim}"

    def _tokens(self, text: str) -> List[str]:
        return [t.lower() for t in _TOKEN.findall(text)]

    def embed_one(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        for tok in self._tokens(text):
            h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
            idx = h % self.dim
            sign = 1.0 if (h >> 8) & 1 else -1.0   # signed hashing dampens collisions
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.embed_one(t) for t in texts]


class OllamaEmbedder:
    """Real local embeddings via Ollama `/api/embeddings`. Model id is configured, not core."""

    def __init__(
        self,
        model: str,
        host: str = "http://127.0.0.1:11434",
        timeout_s: float = 60.0,
        transport: Optional[Callable[[bytes], dict]] = None,
    ) -> None:
        self.model = model
        self.host = host.rstrip("/")
        self.timeout_s = timeout_s
        self.name = f"ollama:{model}"
        self._transport = transport

    def embed_one(self, text: str) -> List[float]:
        # Floor gate, BEFORE-call only (non-empty input, size cap). No sensitivity value
        # reaches this call, so the local-only route check cannot run here; the output is
        # a vector, so the after-call (non-empty text) check does not apply.
        floor.check_pre([text], model_id=self.model, provider_kind="local-ollama",
                        transport="OllamaEmbedder")
        payload = json.dumps({"model": self.model, "prompt": text}).encode("utf-8")
        if self._transport is not None:
            data = self._transport(payload)
        else:
            req = urllib.request.Request(
                self.host + "/api/embeddings", data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read())
        emb = data.get("embedding")
        if not emb:
            raise ValueError(f"embedder {self.model!r} returned no embedding")
        return [float(x) for x in emb]

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.embed_one(t) for t in texts]


def make_embedder(kind: str = "hashing", *, model: Optional[str] = None,
                  host: str = "http://127.0.0.1:11434", dim: int = 256):
    """Select an embedder by name. Default offline/deterministic so callers need no deps."""
    if kind == "hashing":
        return HashingEmbedder(dim=dim)
    if kind == "ollama":
        if not model:
            raise ValueError("ollama embedder requires --model")
        return OllamaEmbedder(model=model, host=host)
    raise ValueError(f"unknown embedder kind {kind!r}")


def embedder_from_registry(model_id: str, registry_path: Optional[str] = None):
    """Resolve an embedding model through the ModelRegistry (the governed path, Loop 3).

    The registry — never a CLI flag — is where the concrete model is named: the entry's
    `serving_tag` becomes the Ollama model, its `endpoint` the host. Fails loudly on an
    unknown id or a non-local adapter. The `--model` flag path is deprecated in favor of
    `--model-id` resolving through here (HARD CONSTRAINT #1 extended to embeddings).
    """
    from pathlib import Path

    from omli.models.registry import load_registry

    path = registry_path or str(
        Path(__file__).resolve().parents[2] / "packs" / "model_registry.example.yaml")
    try:
        entry = load_registry(path).get(model_id)
    except KeyError:
        raise ValueError(f"embedding model_id {model_id!r} not in registry {path}") from None
    if entry.provider_kind != "local-ollama":
        raise ValueError(f"embedding model {model_id!r}: provider {entry.provider_kind!r} "
                         "has no local embeddings adapter")
    return OllamaEmbedder(model=entry.serving_tag, host=entry.endpoint)
