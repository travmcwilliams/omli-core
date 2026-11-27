"""omli.bridge — let one project send another a request *through OMLi*.

A request is an ordinary OMLi artifact chain, so it inherits every primitive:
state lives in the store (Primitive 3), each step is an immutable linked successor
(Primitive 4), and the tool call is sandwiched by deterministic gates (Primitive 2).

    CanonicalInput(request)  ->  DecisionRecord(route)  ->  WorkResult(tool output)  ->  OutcomeRecord(response)

Generic core (Primitive 1): targets are named only in packs/bridge_targets.yaml (data).
No orchestrator is added to the core: `dispatch` is a thin caller (like the ingest CLI
or the viz harness) that walks the fixed chain for one request.
"""

from omli.bridge.client import DEFAULT_REQUEST_STORE, submit_request
from omli.bridge.dispatch import process_pending, process_request, submit_and_process
from omli.bridge.targets import load_targets
from omli.bridge.tool_runner import run_tool

__all__ = [
    "submit_request",
    "submit_and_process",
    "process_request",
    "process_pending",
    "load_targets",
    "run_tool",
    "DEFAULT_REQUEST_STORE",
]
