"""Lexical RAG over OMLi's own corpus — stdlib only, no embeddings.

Ollama's embeddings endpoint is not enabled on the dev box, and OMLi's whole
ethos is "pyyaml-only" — so retrieval here is a small TF-IDF index over the
hub's own knowledge: the ingested project artifacts (var/artifacts.jsonl), the
docs/ tree, CLAUDE.md and README.md, and the committed DS methodology playbook
(notebooks/ds_methodology_playbook.md + notebooks/playbook/*.md — the gitignored
notebooks/inbox/ is never indexed). Given an idea string it returns the most
relevant snippets, which ground the model's three related-idea suggestions.

The index is built lazily and cached per repo root; pass refresh=True to rebuild.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

_REPO = Path(__file__).resolve().parents[2]
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{2,}")
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "not",
    "but", "you", "your", "all", "can", "has", "have", "its", "into", "over",
    "per", "via", "out", "use", "used", "using", "any", "one", "two", "new",
    "see", "via", "etc", "where", "when", "what", "which", "they", "their",
}


def _tokens(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "") if w.lower() not in _STOP]


class _Corpus:
    """A tiny TF-IDF index. Documents are (source, title, text) tuples."""

    def __init__(self, docs: list[tuple[str, str, str]]):
        self.docs = docs
        self.tokenized = [_tokens(t) for (_s, _ti, t) in docs]
        df: dict[str, int] = {}
        for toks in self.tokenized:
            for term in set(toks):
                df[term] = df.get(term, 0) + 1
        n = max(1, len(docs))
        self.idf = {term: math.log(1 + n / (1 + c)) for term, c in df.items()}

    def search(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        q = _tokens(query)
        if not q or not self.docs:
            return []
        qset = set(q)
        scored: list[tuple[float, int]] = []
        for i, toks in enumerate(self.tokenized):
            if not toks:
                continue
            tf: dict[str, int] = {}
            for term in toks:
                if term in qset:
                    tf[term] = tf.get(term, 0) + 1
            if not tf:
                continue
            # length-normalized tf-idf overlap
            score = sum((1 + math.log(c)) * self.idf.get(term, 0.0) for term, c in tf.items())
            score /= math.sqrt(len(toks))
            scored.append((score, i))
        scored.sort(reverse=True)
        out: list[dict[str, Any]] = []
        for score, i in scored[:k]:
            src, title, text = self.docs[i]
            out.append({
                "source": src,
                "title": title,
                "snippet": _trim(text, 280),
                "score": round(score, 4),
            })
        return out


def _trim(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _load_artifacts(path: Path) -> Iterable[tuple[str, str, str]]:
    if not path.exists():
        return []
    out: list[tuple[str, str, str]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        payload = rec.get("payload") if isinstance(rec, dict) else None
        if not isinstance(payload, dict):
            continue
        title = str(payload.get("project") or rec.get("kind") or "artifact")
        # flatten the payload's string-ish values into a searchable blob
        parts = [str(v) for v in payload.values() if isinstance(v, (str, int, float))]
        parts += [str(x) for v in payload.values() if isinstance(v, list) for x in v]
        text = title + " " + " ".join(parts)
        out.append((f"artifact:{title}", title, text))
    return out


def _load_markdown(root: Path) -> Iterable[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    candidates: list[Path] = []
    for name in ("CLAUDE.md", "README.md"):
        p = root / name
        if p.exists():
            candidates.append(p)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        candidates += sorted(docs_dir.rglob("*.md"))
    # The DS methodology playbook — a committed knowledge corpus OMLion grounds
    # data-science answers on. The gitignored notebooks/inbox/ is NOT indexed.
    notebooks_dir = root / "notebooks"
    if notebooks_dir.is_dir():
        top = notebooks_dir / "ds_methodology_playbook.md"
        if top.exists():
            candidates.append(top)
        playbook_dir = notebooks_dir / "playbook"
        if playbook_dir.is_dir():
            candidates += sorted(playbook_dir.rglob("*.md"))
    for p in candidates:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        # source carries the repo-relative posix path so a citation points at the
        # real file/section (e.g. doc:notebooks/playbook/4_clustering_unsupervised.md);
        # top-level docs keep their bare filename for stable back-compat.
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            rel = p.name
        src = f"doc:{rel}" if rel != p.name else f"doc:{p.name}"
        # split long docs into heading-led chunks so retrieval is granular
        for title, chunk in _chunk_markdown(text):
            if chunk.strip():
                out.append((src, title or p.stem, chunk))
    return out


def _chunk_markdown(text: str) -> Iterable[tuple[str, str]]:
    title = ""
    buf: list[str] = []
    for ln in text.splitlines():
        if ln.startswith("#"):
            if buf:
                yield title, "\n".join(buf)
                buf = []
            title = ln.lstrip("# ").strip()
        else:
            buf.append(ln)
        if sum(len(x) for x in buf) > 1200:
            yield title, "\n".join(buf)
            buf = []
    if buf:
        yield title, "\n".join(buf)


def _load_notes(root: Path) -> Iterable[tuple[str, str, str]]:
    """Index the note tool's atomic notes (var/notes/*.md) so typing an idea on the
    canvas surfaces related notes. Read raw (frontmatter + body) to avoid importing
    omli.notes here — the note words (title/distill/body) are all in the file text.
    Source is `note:<id>` so callers can filter note hits from doc/artifact hits."""
    notes_dir = root / "var" / "notes"
    if not notes_dir.is_dir():
        return []
    out: list[tuple[str, str, str]] = []
    for p in sorted(notes_dir.glob("*.md")):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if text.strip():
            out.append((f"note:{p.stem}", p.stem, text))
    return out


_CACHE: dict[str, _Corpus] = {}


def build_corpus(root: Path | None = None, *, refresh: bool = False) -> _Corpus:
    root = root or _REPO
    key = str(root)
    if refresh or key not in _CACHE:
        docs: list[tuple[str, str, str]] = []
        docs += list(_load_artifacts(root / "var" / "artifacts.jsonl"))
        docs += list(_load_markdown(root))
        docs += list(_load_notes(root))
        _CACHE[key] = _Corpus(docs)
    return _CACHE[key]


def retrieve(query: str, k: int = 5, *, root: Path | None = None,
             refresh: bool = False) -> list[dict[str, Any]]:
    """Return up to k corpus snippets most relevant to `query`."""
    return build_corpus(root, refresh=refresh).search(query, k=k)
