"""Read-the-code — let OMLi's local model reason over a project's real source.

Given a project directory and an optional focus query (e.g. "the scoring engine"), it
selects the most relevant source files, reads a bounded slice, and has OMLi's
registry-resolved local model explain what the code does, its approach, and its risks.

Generic and domain-free: it only matches file names/paths/content against the caller's
query — it knows nothing about any vertical. Read-only over the filesystem.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Optional

from omli.models.registry import load_registry

_REPO = Path(__file__).resolve().parents[2]
_REGISTRY = _REPO / "packs" / "backlog" / "registry.yaml"

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
              ".mypy_cache", ".idea", ".ruff_cache", "dist", "build", ".next", "target",
              ".gradle", ".tox", ".cache", "site-packages", ".eggs", "var", "data",
              "outputs", "logs", "cache", "archive"}
_CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".go", ".java", ".rb", ".sql",
             ".c", ".cpp", ".cs", ".php", ".kt", ".swift", ".scala"}
_MAX_FILE_BYTES = 200_000
_GREP_SCAN_CAP = 600


def select_files(root: str | Path, query: str = "", *, max_files: int = 6,
                 max_chars: int = 24_000) -> list[tuple[str, str]]:
    """Pick the most relevant source files for `query` (or the meatiest if no query)."""
    root = Path(root)
    terms = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(t) >= 3]

    cands: list[tuple[int, int, Path]] = []  # (name/path score, size, path)
    for dp, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in files:
            if os.path.splitext(fn)[1].lower() not in _CODE_EXT:
                continue
            full = Path(dp) / fn
            try:
                size = full.stat().st_size
            except OSError:
                continue
            if size > _MAX_FILE_BYTES or size == 0:
                continue
            rel = str(full.relative_to(root)).lower()
            score = sum(3 if t in fn.lower() else (2 if t in rel else 0) for t in terms)
            cands.append((score, size, full))

    if terms:
        matched = [c for c in cands if c[0] > 0]
        if not matched:                       # nothing by name/path → bounded content grep
            matched = _content_matches(cands, terms)
        cands = matched or cands

    # rank: relevance first, then substantial-but-not-huge files
    cands.sort(key=lambda c: (-c[0], -min(c[1], 30_000)))

    out: list[tuple[str, str]] = []
    total = 0
    for _, _, full in cands:
        if len(out) >= max_files or total >= max_chars:
            break
        try:
            txt = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        txt = txt[: max(2_000, max_chars - total)]
        out.append((str(full), txt))
        total += len(txt)
    return out


def _content_matches(cands: list[tuple[int, int, Path]],
                     terms: list[str]) -> list[tuple[int, int, Path]]:
    out = []
    for _, size, full in cands[:_GREP_SCAN_CAP]:
        try:
            head = full.read_text(encoding="utf-8", errors="replace")[:40_000].lower()
        except OSError:
            continue
        hits = sum(head.count(t) for t in terms)
        if hits:
            out.append((min(hits, 5), size, full))
    return out


def _local_model():
    """OMLi's local model for code reading: prefer the larger one, else first Ollama entry."""
    reg = load_registry(_REGISTRY)
    for mid in ("llama3.1-8b",):
        try:
            return reg.get(mid)
        except KeyError:
            pass
    return next((e for e in reg if e.adapter == "ollama"), None)


def read_code(project_dir: str | Path, query: str = "") -> dict:
    """Have OMLi's local model read the selected source and explain it."""
    files = select_files(project_dir, query)
    if not files:
        return {"ok": False, "error": "no source files matched"}
    entry = _local_model()
    if entry is None:
        return {"ok": False, "error": "no local model registered"}

    blob = "\n\n".join(f"===== FILE: {p} =====\n{t}" for p, t in files)
    focus = f" Focus on: {query}." if query.strip() else ""
    prompt = (
        "You are a senior engineer reading the ACTUAL source below from a software project."
        + focus +
        " Explain, citing specific classes/functions: (1) what this code does and its overall"
        " approach, (2) the key components and how they fit together, (3) notable strengths,"
        " and (4) risks, smells, or correctness concerns you would flag. Be concrete and do"
        " NOT invent code that isn't shown.\n\n" + blob + "\n"
    )
    try:
        from omli.models.ollama import generate_completion
        text, data = generate_completion(entry, prompt, temperature=0.2, timeout_s=600)
    except Exception as exc:
        return {"ok": False, "error": f"local model unavailable: {exc}"}
    return {
        "ok": True,
        "model": entry.serving_tag,
        "files": [p for p, _ in files],
        "chars": sum(len(t) for _, t in files),
        "analysis": text.strip(),
        "tokens": {"in": data.get("prompt_eval_count"), "out": data.get("eval_count")},
    }
