"""Attribute keys and alias tables — data, not instrumentation.

Keys follow published OpenTelemetry semantic conventions. Stability of GenAI is
still Development; when the GenAI repo marks stable, update this module only
(adapter-only change — no producer rewrite of historical packs).
"""

from __future__ import annotations

from types import MappingProxyType

# --- CI/CD (produce + consume) ------------------------------------------------

CICD_PIPELINE_NAME = "cicd.pipeline.name"
CICD_PIPELINE_RUN_ID = "cicd.pipeline.run.id"
CICD_PIPELINE_RESULT = "cicd.pipeline.result"
CICD_PIPELINE_ACTION_NAME = "cicd.pipeline.action.name"
CICD_TASK_NAME = "cicd.pipeline.task.name"
CICD_TASK_RUN_ID = "cicd.pipeline.task.run.id"
CICD_TASK_RESULT = "cicd.pipeline.task.run.result"

# Terminal results per cicd conventions (plus common synonyms normalized in code).
CICD_TERMINAL_RESULTS = frozenset(
    {"success", "failure", "error", "cancelled", "canceled", "timeout", "skip", "skipped"}
)
CICD_SUCCESS_RESULTS = frozenset({"success"})

# Cardinality: associating pipeline.run entity with metrics MUST be opt-in (OTel).
# Default off — pack policy, not a silent enable.
DEFAULT_ASSOCIATE_RUN_WITH_METRICS = False

# --- GenAI (produce) ----------------------------------------------------------

GEN_AI_SYSTEM = "gen_ai.system"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_OPERATION = "gen_ai.operation.name"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_RESPONSE_ID = "gen_ai.response.id"

# --- OpenInference → GenAI / generic aliases (ingest only) --------------------
# Keys are OpenInference (or ecosystem) names; values are the canonical key we store.

OPENINFERENCE_ALIASES: MappingProxyType[str, str] = MappingProxyType(
    {
        "input.value": "gen_ai.prompt",
        "output.value": "gen_ai.completion",
        "llm.model_name": GEN_AI_REQUEST_MODEL,
        "llm.token_count.prompt": GEN_AI_USAGE_INPUT_TOKENS,
        "llm.token_count.completion": GEN_AI_USAGE_OUTPUT_TOKENS,
        "openinference.span.kind": "openinference.span.kind",  # retained for diagnostics
        "session.id": "session.id",
        "user.id": "user.id",
    }
)

# Namespaces OMLi producers may emit.
PRODUCER_NAMESPACES = frozenset({"gen_ai", "cicd", "service", "error", "exception"})
