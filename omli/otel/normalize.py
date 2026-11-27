"""Normalize OTLP-ish span dicts into a single attribute dialect.

Accepts:
  - OTLP JSON span objects (`attributes` as list of {key, value} or flat dict)
  - already-flat attribute maps
  - OpenInference keys (mapped via OPENINFERENCE_ALIASES)

Does not talk to the network. Does not invent missing results as success.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from omli.otel.conventions import OPENINFERENCE_ALIASES


@dataclass(frozen=True)
class NormalizedSpan:
    """One span after alias resolution and type flattening."""

    name: str
    trace_id: str
    span_id: str
    parent_span_id: str
    kind: str
    start_time_unix_nano: int
    end_time_unix_nano: int
    status_code: str
    attributes: Mapping[str, Any]

    @property
    def duration_ms(self) -> Optional[float]:
        if self.end_time_unix_nano <= 0 or self.start_time_unix_nano <= 0:
            return None
        if self.end_time_unix_nano < self.start_time_unix_nano:
            return None
        return (self.end_time_unix_nano - self.start_time_unix_nano) / 1_000_000.0

    def get(self, key: str, default: Any = None) -> Any:
        return self.attributes.get(key, default)


def _otlp_value(raw: Any) -> Any:
    """Unpack OTLP AnyValue wrappers if present."""
    if not isinstance(raw, Mapping):
        return raw
    for k in (
        "stringValue",
        "string_value",
        "intValue",
        "int_value",
        "doubleValue",
        "double_value",
        "boolValue",
        "bool_value",
    ):
        if k in raw:
            return raw[k]
    if "arrayValue" in raw or "array_value" in raw:
        arr = raw.get("arrayValue") or raw.get("array_value") or {}
        values = arr.get("values") or []
        return [_otlp_value(v) for v in values]
    if "kvlistValue" in raw or "kvlist_value" in raw:
        return raw
    return raw


def _flatten_attributes(attrs: Any) -> dict[str, Any]:
    if attrs is None:
        return {}
    if isinstance(attrs, Mapping):
        # Already flat, or map of key -> OTLP value
        out: dict[str, Any] = {}
        for k, v in attrs.items():
            out[str(k)] = _otlp_value(v)
        return out
    if isinstance(attrs, list):
        out = {}
        for item in attrs:
            if not isinstance(item, Mapping):
                continue
            key = item.get("key")
            if key is None:
                continue
            out[str(key)] = _otlp_value(item.get("value"))
        return out
    return {}


def _apply_aliases(attrs: Mapping[str, Any]) -> dict[str, Any]:
    """Map OpenInference → canonical; prefer already-canonical if both present."""
    out = dict(attrs)
    for src, dest in OPENINFERENCE_ALIASES.items():
        if src in out and dest not in out:
            out[dest] = out[src]
    return out


def _status_code(raw: Any) -> str:
    if raw is None:
        return "UNSET"
    if isinstance(raw, Mapping):
        code = raw.get("code") or raw.get("status_code")
        if code is None:
            return "UNSET"
        raw = code
    s = str(raw).upper()
    if s in {"0", "STATUS_CODE_UNSET", "UNSET"}:
        return "UNSET"
    if s in {"1", "STATUS_CODE_OK", "OK"}:
        return "OK"
    if s in {"2", "STATUS_CODE_ERROR", "ERROR"}:
        return "ERROR"
    return s


def normalize_span(raw: Mapping[str, Any]) -> NormalizedSpan:
    """Normalize one span dict."""
    attrs = _apply_aliases(_flatten_attributes(raw.get("attributes")))
    start = int(raw.get("startTimeUnixNano") or raw.get("start_time_unix_nano") or 0)
    end = int(raw.get("endTimeUnixNano") or raw.get("end_time_unix_nano") or 0)
    return NormalizedSpan(
        name=str(raw.get("name") or ""),
        trace_id=str(raw.get("traceId") or raw.get("trace_id") or ""),
        span_id=str(raw.get("spanId") or raw.get("span_id") or ""),
        parent_span_id=str(
            raw.get("parentSpanId") or raw.get("parent_span_id") or ""
        ),
        kind=str(raw.get("kind") or raw.get("span_kind") or ""),
        start_time_unix_nano=start,
        end_time_unix_nano=end,
        status_code=_status_code(raw.get("status")),
        attributes=attrs,
    )


def normalize_spans(items: Iterable[Mapping[str, Any]]) -> tuple[NormalizedSpan, ...]:
    return tuple(normalize_span(item) for item in items)


def extract_spans_from_otlp_json(doc: Mapping[str, Any]) -> tuple[NormalizedSpan, ...]:
    """Pull spans from a resourceSpans OTLP JSON export body."""
    out: list[NormalizedSpan] = []
    for rs in doc.get("resourceSpans") or doc.get("resource_spans") or ():
        if not isinstance(rs, Mapping):
            continue
        for ss in rs.get("scopeSpans") or rs.get("scope_spans") or ():
            if not isinstance(ss, Mapping):
                continue
            for sp in ss.get("spans") or ():
                if isinstance(sp, Mapping):
                    out.append(normalize_span(sp))
    # Also accept a bare list under "spans"
    for sp in doc.get("spans") or ():
        if isinstance(sp, Mapping):
            out.append(normalize_span(sp))
    return tuple(out)
