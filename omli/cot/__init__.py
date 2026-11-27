"""Chain-of-thought reasoner: a model-agnostic, gated decision tree that grows downward.

Public surface:
    reason(...)            -> run one trace (engine; gate sandwich inside)
    continue_reasoning(...) -> steer an existing tree with more steps (new nodes only)
    suggest_next_steps(...) -> AI next-step steers grounded in the tree so far
    run_reasoning(...)     -> resolve a model, reason, persist + seal the artifact chain
    run_continuation(...)  -> resolve a model, extend a tree, seal a linked chain
    run_suggestions(...)   -> resolve a model, propose next-step steers
    ThoughtNode/ThoughtTrace -> the immutable tree model
    record_trace(...)      -> append CanonicalInput -> Spec -> DecisionRecord to the store
"""

from omli.cot.artifacts import record_continuation, record_trace
from omli.cot.engine import continue_reasoning, reason, suggest_next_steps
from omli.cot.models import KINDS, ThoughtNode, ThoughtTrace
from omli.cot.service import run_continuation, run_reasoning, run_suggestions
from omli.cot.store import list_traces, load_trace, save_trace

__all__ = [
    "reason",
    "continue_reasoning",
    "suggest_next_steps",
    "run_reasoning",
    "run_continuation",
    "run_suggestions",
    "record_trace",
    "record_continuation",
    "ThoughtNode",
    "ThoughtTrace",
    "KINDS",
    "save_trace",
    "load_trace",
    "list_traces",
]
