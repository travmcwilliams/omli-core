"""OpenTelemetry convention helpers for OMLi ingest (no SDK required).

Producer policy (dr_gitviz_002 Q3): emit GenAI (`gen_ai.*`) and CI/CD (`cicd.*`).
OpenInference attribute names are accepted only on the *ingest* path via alias
mapping — never as a second emission dialect from OMLi code.
"""

from omli.otel.conventions import (
    CICD_PIPELINE_RESULT,
    GEN_AI_OPERATION,
    OPENINFERENCE_ALIASES,
)
from omli.otel.normalize import NormalizedSpan, normalize_span, normalize_spans

__all__ = [
    "CICD_PIPELINE_RESULT",
    "GEN_AI_OPERATION",
    "OPENINFERENCE_ALIASES",
    "NormalizedSpan",
    "normalize_span",
    "normalize_spans",
]
