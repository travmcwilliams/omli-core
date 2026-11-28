"""Claude-session transcripts as a log source — every session's work AND its thinking.

Claude Code writes one JSONL transcript per session under
``~/.claude/projects/<project-slug>/<session-id>.jsonl``: user prompts, assistant turns
(text, extended-thinking blocks, tool calls), tool results — each stamped with session id,
working directory, git branch, and timestamp. This module ingests those files into the
same unified records table as the ``var/`` logs, so "what was any session doing (and
thinking) when it touched X" becomes a SQL query — and, through the prep/embed stages, a
semantic search.

Only conversation rows (``user`` / ``assistant``) become records; UI-state rows (mode
changes, file snapshots, titles) are skipped. Transcripts are Layer-B tooling logs about
how the work was made — the database stays a rebuildable derived projection of them,
never a second source of truth.

Honesty note on "thinking": recent Claude Code versions persist extended-thinking blocks
signature-only (``thinking: ""`` + signature) — verified empty across all 855 thinking
rows here on 2026-07-07. Those rows are still ingested as timestamped *events* (reasoning
happened, when, in which session), but the searchable trail of intent is the assistant's
visible narration text plus the full tool-call/result sequence, which ARE captured
verbatim. If a future version persists thinking text again, it flows in unchanged.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from omli.logdb.db import LogDB
from omli.logdb.ingest import IngestReport, SourceReport, _utcnow, normalize_ts
from omli.logdb.sources import _as_text

# Conversation rows become records; everything else in a transcript is UI state.
_CONVERSATION_TYPES = ("user", "assistant")

# Caps keep one pathological turn from dominating the corpus.
_PART_CAP = 4_000
_ROW_CAP = 20_000


def default_transcripts_root() -> Path:
    """Where Claude Code keeps per-project session transcripts."""
    return Path.home() / ".claude" / "projects"


def discover_transcripts(root: Path, slug: Optional[str] = None) -> List[Path]:
    """Every session transcript under ``root`` (one project dir deep), newest last."""
    base = root / slug if slug else root
    pattern = "*.jsonl" if slug else "*/*.jsonl"
    return sorted(p for p in base.glob(pattern) if p.is_file())


def _flatten_part(part: Dict[str, Any]) -> tuple[str, str]:
    """One content part -> (part kind, text contribution)."""
    ptype = str(part.get("type") or "")
    if ptype == "thinking":
        return ptype, str(part.get("thinking") or "")
    if ptype == "text":
        return ptype, str(part.get("text") or "")
    if ptype == "tool_use":
        name = str(part.get("name") or "?")
        args = _as_text(part.get("input"), cap=_PART_CAP)
        return ptype, f"[tool_use {name}] {args}"
    if ptype == "tool_result":
        inner = part.get("content")
        if isinstance(inner, list):
            texts = [str(c.get("text") or "") for c in inner
                     if isinstance(c, dict) and c.get("type") == "text"]
            body = " ".join(t for t in texts if t)
        else:
            body = _as_text(inner, cap=_PART_CAP)
        return ptype, body
    if ptype == "image":
        return ptype, "[image]"      # never flatten base64 payloads into embeddable text
    # Any other part type (document, audio, future kinds) is likewise binary-ish: a JSON
    # dump would leak base64 into the searchable text — record the event, not the bytes.
    return ptype or "unknown", f"[{ptype or 'unknown'}]"


def normalize_transcript_row(raw: Dict[str, Any]) -> Optional[Dict[str, Optional[str]]]:
    """Map one transcript line onto the unified record fields; None = not a record."""
    rtype = str(raw.get("type") or "")
    if rtype not in _CONVERSATION_TYPES:
        return None
    message = raw.get("message") or {}
    content = message.get("content")

    parts: List[str] = []
    texts: List[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            pkind, ptext = _flatten_part(part)
            if pkind not in parts:
                parts.append(pkind)
            if ptext:
                texts.append(ptext[:_PART_CAP])

    kind = rtype + (":" + "+".join(parts) if parts else "")
    session = str(raw.get("sessionId") or "")
    cwd = str(raw.get("cwd") or "")
    return {
        "ts": str(raw.get("timestamp") or "") or None,
        # lowercase: activity/artifact rows use lowercase project ids; keep one spelling
        "project": (Path(cwd).name.lower() if cwd else None),
        "kind": kind,
        "actor": f"session:{session[:8]}" if session else None,
        "status": str(raw.get("gitBranch") or "") or None,
        "text": " ".join(texts)[:_ROW_CAP],
    }


def ingest_transcripts(
    root: str | Path,
    db: LogDB,
    *,
    force: bool = False,
    slug: Optional[str] = None,
) -> IngestReport:
    """Ingest every session transcript under ``root`` into ``db``, idempotently.

    Sources are namespaced ``transcripts/<project-slug>/<session-id>.jsonl`` so they
    never collide with ``var/`` logs. Unchanged files (same size + mtime) skip outright;
    appended lines land on the next run; corrupt lines are counted, never fatal.
    """
    root = Path(root)
    report = IngestReport()
    now = _utcnow()

    for path in discover_transcripts(root, slug=slug):
        rel = f"transcripts/{path.parent.name}/{path.name}"
        sr = SourceReport(source=rel, registered=True)
        report.sources.append(sr)

        stat = path.stat()
        prev = db.query(
            "SELECT file_bytes, file_mtime FROM sources WHERE source = ?", (rel,))
        if prev and not force and prev[0]["file_bytes"] == stat.st_size \
                and prev[0]["file_mtime"] == stat.st_mtime:
            sr.skipped = True
            continue

        rows = []
        for line_no, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            sr.n_lines += 1
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    raise ValueError("non-object row")
            except ValueError:
                sr.n_bad += 1
                continue
            norm = normalize_transcript_row(raw)
            if norm is None:            # UI-state row: valid, deliberately not a record
                continue
            text = norm["text"] or ""
            rows.append({
                "record_id": hashlib.sha256((rel + "\n" + line).encode("utf-8")).hexdigest(),
                "source": rel,
                "line_no": line_no,
                "ts": normalize_ts(norm["ts"]),
                "project": norm["project"],
                "kind": norm["kind"],
                "actor": norm["actor"],
                "status": norm["status"],
                "text": text,
                "n_chars": len(text),
                "raw": line,
                "ingested_at": now,
            })

        sr.n_new = db.upsert_records(rows) if rows else 0
        db.record_source(
            source=rel, registered=1, n_lines=sr.n_lines,
            n_records=len(rows), n_bad_lines=sr.n_bad,
            file_bytes=stat.st_size, file_mtime=stat.st_mtime, ingested_at=now,
        )
    return report
