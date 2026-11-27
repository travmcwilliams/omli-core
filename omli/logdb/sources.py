"""Source registry — which files under ``var/`` are logs, and how to read their rows.

Every source is described by a ``SourceSpec`` naming the JSON fields that carry the
timestamp, project, kind, actor, status, and embeddable text for that log's row shape.
Three row families cover almost everything:

- the artifact-log shape (``id/kind/created_at/payload/provenance``) — artifacts.jsonl,
  requests.jsonl, fresh_compare.jsonl, theater/*.jsonl;
- the activity shape (``project/action/status/detail/ts``) — activity.jsonl;
- one-off shapes — lessons, retros, sprints, token_usage, context_eval, mindmap_events.

Derived projections (``vectors*.jsonl`` — embedding indexes, not logs) are excluded so the
database never ingests its own downstream products. Unknown ``*.jsonl`` files fall back to
a generic spec that scavenges common field names, so new logs are picked up without code
changes (flagged as ``registered=False`` in the ingest report).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class SourceSpec:
    """How to interpret one log file's rows."""

    name: str                       # source id == path relative to var/, posix-style
    ts_fields: tuple = ("ts", "at", "created_at")
    project_fields: tuple = ("project",)
    kind_fields: tuple = ("action", "kind", "op", "type", "step", "phase")
    actor_fields: tuple = ("actor", "actor_name")
    status_fields: tuple = ("status",)
    text_fields: tuple = ()         # in priority order; empty -> generic scavenge
    registered: bool = True
    format: str = "jsonl"           # "jsonl" | "text" (plain .log — one record per line)


# Files that are derived projections (including this package's own products), not logs —
# never ingested, so the database can't eat its own output.
EXCLUDED_NAMES = ("vectors", "logdb")   # any *.jsonl whose stem contains one of these


_REGISTRY: Dict[str, SourceSpec] = {s.name: s for s in [
    SourceSpec("activity.jsonl", text_fields=("detail",)),
    SourceSpec("artifacts.jsonl", text_fields=("payload",)),
    SourceSpec("requests.jsonl", text_fields=("payload",)),
    SourceSpec("fresh_compare.jsonl", text_fields=("payload",)),
    SourceSpec("lessons.jsonl", kind_fields=("type",), text_fields=("text",)),
    SourceSpec("issues.jsonl", kind_fields=("type", "severity"), text_fields=("text",)),
    SourceSpec("retros.jsonl", kind_fields=("source",), text_fields=("summary",)),
    SourceSpec("sprints.jsonl", kind_fields=("phase",)),
    SourceSpec("token_usage.jsonl", kind_fields=("step",)),
    SourceSpec("context_eval.jsonl", text_fields=("summary",)),
    SourceSpec("governance_findings.jsonl", kind_fields=("kind",), text_fields=("summary",)),
    SourceSpec("mindmap_events.jsonl", kind_fields=("op",), text_fields=("detail",)),
    SourceSpec("runtime.jsonl", kind_fields=("event",), text_fields=("detail",)),
]}


def spec_for(rel_name: str) -> SourceSpec:
    """The registered spec for a source, or a generic fallback for unknown logs."""
    if rel_name in _REGISTRY:
        return _REGISTRY[rel_name]
    base = Path(rel_name).name
    if base in _REGISTRY:  # theater/chain.jsonl etc. share the artifact-log shape
        return _REGISTRY[base]
    if rel_name.startswith("theater/"):
        return SourceSpec(rel_name, text_fields=("payload",))
    if rel_name.startswith("runtime/"):  # daily files share runtime.jsonl's shape
        return SourceSpec(rel_name, kind_fields=("event",), text_fields=("detail",))
    if rel_name.startswith("events/"):   # durable EventBus sink (omli.events.sink)
        # Only rejection/error reasons are embeddable text; the rest of an event row is
        # structured signal (facets + metric columns), queryable but never corpus bloat.
        return SourceSpec(rel_name, kind_fields=("event",), text_fields=("reason",))
    if rel_name.endswith(".log"):        # plain-text logs: one record per line
        return SourceSpec(rel_name, format="text")
    return SourceSpec(rel_name, registered=False)


def discover_sources(var_dir: Path) -> List[Path]:
    """Every ingestable log under var/ (top level + one directory deep).

    ``*.jsonl`` are structured logs; ``*.log`` are plain-text (uvicorn/server output)
    and ingest line-per-record so nothing written under var/ escapes collection.
    """
    found: List[Path] = []
    for pattern in ("*.jsonl", "*/*.jsonl", "*.log", "*/*.log"):
        for p in sorted(var_dir.glob(pattern)):
            if any(x in p.stem for x in EXCLUDED_NAMES):
                continue
            found.append(p)
    return found


# File extensions under var/ that are state/documents, not logs — reported as such by the
# coverage audit rather than silently ignored.
_STATE_EXTS = {".json", ".md", ".txt", ".pptx", ".csv", ".py", ".pyc", ".html", ".yaml"}


def coverage(var_dir: Path) -> List[dict]:
    """Audit EVERY file under var/ (recursive): is it collected, and if not, why not.

    This is how "all logs are collected" stays a checked fact instead of an assumption:
    anything log-shaped that isn't ingested shows up as ``uncollected``.
    """
    collected = {p.relative_to(var_dir).as_posix() for p in discover_sources(var_dir)}
    out: List[dict] = []
    for p in sorted(var_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(var_dir).as_posix()
        if rel in collected:
            status = "collected"
        elif any(x in p.stem for x in EXCLUDED_NAMES) or rel.endswith(".sqlite"):
            status = "projection"      # derived from the logs (vector indexes, this db)
        elif p.suffix.lower() in _STATE_EXTS:
            status = "state"           # documents/state, not an event log
        elif p.suffix in (".jsonl", ".log"):
            status = "uncollected"     # log-shaped but too deep / unmatched — a gap
        else:
            status = "other"
        st = p.stat()
        out.append({"path": rel, "status": status, "bytes": st.st_size,
                    "mtime": st.st_mtime})
    return out


# -- row normalization --------------------------------------------------------

# Training-relevant fields harvested from ANY row shape into typed columns (the hot
# axes: what ran, on which model, at what cost) and a facets JSON (the categorical
# long tail). Candidate lists cover the field-name variants across row families.
_MODEL_FIELDS = ("model", "model_id", "served", "from_model")
_MS_FIELDS = ("ms", "run_ms", "latency_ms", "duration_ms")
_IN_TOK_FIELDS = ("in_tok", "input_tokens", "tokens_in")
_OUT_TOK_FIELDS = ("out_tok", "output_tokens", "tokens_out")
_FACET_FIELDS = (
    "pack", "attempt", "passed", "confidence", "threshold", "output_kind",
    "trigger", "from_model", "to_model", "escalations", "served", "error",
    "reason", "method", "path", "step", "intent", "to", "frm", "target", "task",
)


def _number(row: Dict[str, Any], names: tuple) -> Optional[float]:
    for n in names:
        v = row.get(n)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _extract_facets(row: Dict[str, Any]) -> Dict[str, Any]:
    """Scalar-valued categorical fields worth filtering training sets by."""
    out: Dict[str, Any] = {}
    for name in _FACET_FIELDS:
        v = row.get(name)
        if isinstance(v, (str, int, float, bool)) and v != "":
            out[name] = v
    return out


def _first(row: Dict[str, Any], names: tuple) -> Optional[Any]:
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return v
    return None


def _as_text(value: Any, cap: int = 20_000) -> str:
    """Flatten any JSON value to embeddable text (dicts/lists -> compact JSON)."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    return text[:cap]


def _scavenge_text(row: Dict[str, Any]) -> str:
    """Generic fallback: join the row's string-valued fields, longest first."""
    strings = [v for v in row.values() if isinstance(v, str) and len(v) > 2]
    strings.sort(key=len, reverse=True)
    return " | ".join(strings[:5])


def normalize_row(spec: SourceSpec, row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one raw JSON row onto the unified record fields (all-but-raw)."""
    project = _first(row, spec.project_fields)
    actor = _first(row, spec.actor_fields)
    model = _first(row, _MODEL_FIELDS)
    prov = row.get("provenance")
    if isinstance(prov, dict):
        project = project or prov.get("project")
        actor = actor or prov.get("agent")
        # artifact rows name their model in the provenance stamp, not at top level
        model_ref = prov.get("model_ref")
        if model is None and isinstance(model_ref, dict):
            model = model_ref.get("model_id")
    payload = row.get("payload")
    if project is None and isinstance(payload, dict):
        project = payload.get("project")

    if spec.text_fields:
        text = _as_text(_first(row, spec.text_fields))
    else:
        text = _scavenge_text(row)

    in_tok = _number(row, _IN_TOK_FIELDS)
    out_tok = _number(row, _OUT_TOK_FIELDS)
    return {
        "ts": _as_text(_first(row, spec.ts_fields), cap=64) or None,
        "project": _as_text(project, cap=128) or None,
        "kind": _as_text(_first(row, spec.kind_fields), cap=128) or None,
        "actor": _as_text(actor, cap=128) or None,
        "status": _as_text(_first(row, spec.status_fields), cap=64) or None,
        "event": _as_text(row.get("event"), cap=64) or None,
        "model": _as_text(model, cap=128) or None,
        "ms": _number(row, _MS_FIELDS),
        "in_tok": int(in_tok) if in_tok is not None else None,
        "out_tok": int(out_tok) if out_tok is not None else None,
        "facets": _extract_facets(row),
        "text": text,
    }
