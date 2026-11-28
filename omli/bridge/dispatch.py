"""Dispatch — walk a request through OMLi's chain, gates and all.

`process_request` turns one CanonicalInput(request) into an OutcomeRecord(response):

    pre-gate (in scope?) -> route -> [tool call wrapped by post-gate] -> finalize

Generic (Primitive 1): the set of valid `to` targets and how to invoke each one comes
from packs/bridge_targets.yaml (data), not from code here. It emits the same event names
the Warehouse Control Room animates, so a bridge run can be watched on the floor too.
This is a caller, not a coordinator: every fact is an artifact in the store.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any, Callable, Optional

from omli import hardware, metrics
from omli.artifacts import Artifact, ArtifactStore, succeed
from omli.bridge.client import DEFAULT_REQUEST_STORE, submit_request
from omli.bridge.targets import load_targets
from omli.bridge.tool_runner import run_tool
from omli.events.bus import EventBus
from omli.gates.post import PostGate
from omli.gates.pre import PreGate


def _emitter(bus: Optional[EventBus]) -> Callable[..., None]:
    if bus is None:
        return lambda name, **payload: None
    return lambda name, **payload: bus.emit(name, payload)


def process_request(
    request: Artifact,
    store: ArtifactStore,
    *,
    bus: Optional[EventBus] = None,
    targets: Optional[dict] = None,
    tool_overrides: Optional[dict] = None,
) -> Artifact:
    """Process one request artifact end-to-end, writing every step to `store`."""
    metrics.incr("bridge.request")
    # Bridge runs produce the decision→outcome pairs the training corpus wants durable;
    # enable the sink beside the request store (tmp store in tests → tmp events dir).
    from omli.events import sink
    if not sink.is_enabled() and getattr(store, "log_path", None):
        sink.enable(Path(store.log_path).resolve().parent / "events")
    emit = _emitter(bus)
    targets = targets if targets is not None else load_targets()
    p = request.payload
    to = p.get("to")
    intent = p.get("intent")
    data_ref = p.get("data_ref")
    params = dict(p.get("params") or {})
    target = params.get("target")
    task = params.get("task", "regression")
    # The request's free-text body. `task` is the one-line intent; some targets need the
    # context behind it (a decision engine orienting over a document, not just its title).
    # Optional and defaults to empty — a target that declares no {description} ignores it.
    description = str(params.get("description") or "")

    # 1) PRE-GATE — deterministic scope check before any work.
    emit("pre_gate", artifact=request.id, to=to, frm=p.get("from"))
    pre = PreGate().check(request)
    if not pre.passed:
        return _finalize(store, request, request, status="rejected", reason=pre.reason, emit=emit)
    if to not in targets:
        return _finalize(store, request, request, status="no_route",
                         reason=f"no bridge target for to={to!r}", emit=emit)
    cfg = targets[to]
    # stdout/fetch targets (e.g. a prompt server) consume no input data and need no
    # target column; only data-shaped targets (e.g. AutoML) require them.
    requires_data = str(cfg.get("result_medium", "file")) != "stdout"
    if requires_data and not data_ref:
        return _finalize(store, request, request, status="rejected",
                         reason="missing data_ref", emit=emit)
    if requires_data and not target:
        return _finalize(store, request, request, status="rejected",
                         reason="missing params.target", emit=emit)

    # 2) GATEKEEPER → Spec. The canonical front door: scope is confirmed, the request is
    # sensitivity-tagged, and that tag propagates down the chain (Primitive 3 — no step is
    # skipped, and cross-project data never moves untagged).
    sensitivity = _classify_sensitivity(data_ref)
    # The front door records the ask in full — including the free-text body, so the chain
    # shows what was actually requested. Downstream steps carry only its signature (below):
    # a body can be large, and the Spec is already its durable record.
    desc_sig = _text_signature(description)
    spec = succeed(
        request, "Spec",
        {"intent": intent, "to": to, "data_ref": data_ref, "target": target, "task": task,
         "description": description, "description_sig": desc_sig,
         "scope": "in-scope", "sensitivity": sensitivity},
        agent="Gatekeeper", pack_name="bridge", pack_version="0.1.0",
    )
    store.write(spec)
    emit("wrote", artifact=spec.id, kind="Spec", sensitivity=sensitivity)

    # 3) ROUTE — deterministic routing record, derived from the Spec.
    decision = succeed(
        spec, "DecisionRecord",
        {"route": to, "intent": intent, "target": target, "task": task, "data_ref": data_ref,
         "description_sig": desc_sig, "sensitivity": sensitivity},
        agent="OmliRouter", pack_name="bridge", pack_version="0.1.0",
    )
    store.write(decision)
    emit("routed", artifact=decision.id, route=to)

    # 3) TOOL CALL — the action of this lane (analogue of a model call). A long tool (e.g.
    #    the 30-min AutoML run) is not re-invoked when an identical prior request already
    #    produced a successful result: the append-only store IS the cache. The reuse key is
    #    (route, target, task, data_ref) plus a content signature of the input, so a changed
    #    dataset never reuses a stale result; with no signature we always run (fail-safe).
    data_sig = _data_signature(data_ref)
    cached = _find_cached_result(store, to=to, target=target, task=task,
                                 data_ref=data_ref, data_sig=data_sig, desc_sig=desc_sig)
    from_cache = cached is not None
    # Sample the machine before the clock and time the tool call, so the bridge's
    # post_gate carries the same cost row the core Agent emits (omli/agents/base.py).
    gpu_at_call = hardware.gpu_state()
    invoke_started = perf_counter()
    if from_cache:
        emit("cache_hit", artifact=decision.id, model=to)
        result = cached
    else:
        emit("model_call", artifact=decision.id, model=to)
        result = run_tool(to, cfg, data_ref=data_ref, target=target, task=task,
                          description=description, overrides=tool_overrides)
    invoke_ms = round((perf_counter() - invoke_started) * 1000.0, 1)

    # 4) POST-GATE — validate the (fresh or reused) result is usable.
    candidate = {"text": json.dumps(result), "status": result.get("status")}
    post = PostGate().check(candidate, required_fields=("text", "status"))
    # Full cost row at key-parity with the core Agent. A bridge target is a subprocess
    # tool, not a token-metered model call, so confidence/threshold/in_tok/out_tok are
    # genuinely None here (honest nulls, never fabricated); `model` is the route and
    # `ms` is the real tool wall-clock — the field bench/baseline needs to keep the row.
    emit("post_gate", artifact=decision.id, passed=post.passed,
         confidence=None, threshold=None, model=to, pack="bridge@0.1.0",
         in_tok=None, out_tok=None, ms=invoke_ms, gpu=gpu_at_call)

    work = succeed(
        decision, "WorkResult",
        {"text": json.dumps(result), "status": result.get("status"),
         "result_project_id": result.get("project_id"),
         "backend": (result.get("metrics") or {}).get("backend"),
         "output": result.get("output"),
         "content_type": result.get("content_type"),
         # request identity + input signature, so this result is itself cacheable
         "route": to, "target": target, "task": task, "data_ref": data_ref,
         "data_sig": data_sig, "description_sig": desc_sig, "from_cache": from_cache,
         "sensitivity": sensitivity},
        agent="ToolAgent", pack_name="bridge", pack_version="0.1.0",
    )
    store.write(work)

    if not post.passed or result.get("status") == "error":
        emit("blocked_post", artifact=work.id, reason=result.get("error", "tool error"))
        return _finalize(store, work, request, status="error",
                         reason=result.get("error", "tool failed"), emit=emit, result=result,
                         sensitivity=sensitivity)

    emit("wrote", artifact=work.id, kind="WorkResult")
    return _finalize(store, work, request, status=result.get("status", "success"),
                     reason=None, emit=emit, result=result, sensitivity=sensitivity)


def _data_signature(data_ref) -> str:
    """A content signature of the request's input data, so a changed dataset busts the cache.

    A readable local file → sha256 of its bytes (streamed, so a large dataset is fine — even a
    big hash is far cheaper than re-running the tool). Anything not a readable local file → ''
    which DISABLES reuse (we always run), because we cannot prove the input is unchanged.
    """
    if not data_ref:
        return ""
    ref = str(data_ref)
    if ref.startswith("file://"):
        ref = ref[len("file://"):]
    try:
        path = Path(ref)
        if not path.is_file():
            return ""
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _find_cached_result(store, *, to, target, task, data_ref, data_sig,
                        desc_sig="") -> Optional[dict]:
    """A prior successful tool result for the identical request, or None — a store-native cache.

    The append-only chain already holds every past run, so an identical NEW request can reuse
    one instead of re-invoking the tool. Reuse requires a matching data signature (no signature
    → no reuse), so a changed dataset never returns a stale result. Newest match wins.

    The free-text body is part of request identity: two requests with the same `task` but
    different descriptions are different questions and must not share a result. Results
    predating the description param carry no signature; absent and empty compare equal, so
    a body-less request still reuses them.
    """
    if not data_sig:
        return None
    for work in reversed(store.by_kind("WorkResult")):
        wp = work.payload
        if (wp.get("status") == "success"
                and wp.get("route") == to and wp.get("target") == target
                and wp.get("task") == task and wp.get("data_ref") == data_ref
                and wp.get("data_sig") == data_sig
                and (wp.get("description_sig") or "") == (desc_sig or "")):
            try:
                return json.loads(wp.get("text") or "null")
            except (ValueError, TypeError):
                return None
    return None


def _text_signature(text: str) -> str:
    """A content signature of the request's free-text body; '' when there is none.

    Empty maps to '' rather than the hash of the empty string, so a request with no body is
    indistinguishable from one predating this field and reuses its cached results.
    """
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _classify_sensitivity(data_ref) -> str:
    """Deterministic, domain-free sensitivity tag for the gatekeeper.

    Local data leaving its origin project is 'restricted:local-data'; anything else 'open'.
    Generic on purpose (Primitive 1) — domain rules belong in a pack, not here.
    """
    if not data_ref:
        return "none"
    ref = str(data_ref).lower()
    if ref.startswith("file://") or ref.startswith("/") or ":\\" in ref or ":/" in ref:
        return "restricted:local-data"
    return "open"


def _finalize(store, predecessor, request, *, status, reason, emit, result=None,
              sensitivity=None) -> Artifact:
    """Write the terminal OutcomeRecord (the response) and announce it."""
    p = request.payload
    params = dict(p.get("params") or {})
    payload: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "request_id": request.id,
        "request_from": p.get("from"),
        "request_to": p.get("to"),
        "intent": p.get("intent"),
        "data_ref": p.get("data_ref"),
        "target": params.get("target"),
        "task": params.get("task", "regression"),
        "sensitivity": sensitivity,
    }
    if result is not None:
        payload["metrics"] = result.get("metrics")
        payload["result_project_id"] = result.get("project_id")
        payload["leaderboard_top"] = result.get("leaderboard_top")
        payload["completed_stages"] = result.get("completed_stages")
        # stdout/fetch targets carry their captured output straight on the response.
        if result.get("output") is not None:
            payload["output"] = result.get("output")
            payload["content_type"] = result.get("content_type")
    out = succeed(
        predecessor, "OutcomeRecord", payload,
        agent="BridgeDispatcher", pack_name="bridge", pack_version="0.1.0",
    )
    store.write(out)
    emit("shipped", artifact=out.id, kind="OutcomeRecord", status=status)
    return out


def process_pending(
    store_path: Optional[str | Path] = None,
    *,
    bus: Optional[EventBus] = None,
    tool_overrides: Optional[dict] = None,
) -> list[Artifact]:
    """Process every request that has not yet reached an OutcomeRecord. Idempotent."""
    path = Path(store_path) if store_path else DEFAULT_REQUEST_STORE
    store = ArtifactStore.from_log(path, bus=bus)
    targets = load_targets()
    outs: list[Artifact] = []
    for ci in store.by_kind("CanonicalInput"):
        if store.is_terminal_done(ci.id):
            continue
        outs.append(process_request(ci, store, bus=bus, targets=targets,
                                    tool_overrides=tool_overrides))
    return outs


def submit_and_process(
    *,
    from_: str,
    to: str,
    intent: str,
    data_ref: Optional[str] = None,
    params: Optional[dict] = None,
    store_path: Optional[str | Path] = None,
    bus: Optional[EventBus] = None,
    tool_overrides: Optional[dict] = None,
) -> Artifact:
    """Convenience round-trip: submit a request and process it; return the response."""
    rid = submit_request(from_=from_, to=to, intent=intent, data_ref=data_ref,
                          params=params, store_path=store_path)
    path = Path(store_path) if store_path else DEFAULT_REQUEST_STORE
    store = ArtifactStore.from_log(path, bus=bus)
    request = store.get(rid)
    assert request is not None
    return process_request(request, store, bus=bus, tool_overrides=tool_overrides)
