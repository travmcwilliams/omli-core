"""The client a calling project uses to submit a request into OMLi.

`submit_request` writes a CanonicalInput (the request) into OMLi's durable request
store. That's the whole "send" — everything after is OMLi's chain. The store path is
resolved from OMLi's own package location, so the request lands *in OMLi* no matter
which project's working directory the caller runs from.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from omli.artifacts import ArtifactStore, Provenance, new_artifact

# omli/bridge/client.py -> parents[2] == repo root (the checkout folder)
_OMLI_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REQUEST_STORE = _OMLI_ROOT / "var" / "requests.jsonl"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def submit_request(
    *,
    from_: str,
    to: str,
    intent: str,
    data_ref: Optional[str] = None,
    params: Optional[Mapping[str, Any]] = None,
    note: Optional[str] = None,
    store_path: Optional[str | Path] = None,
) -> str:
    """Append a request CanonicalInput to OMLi's request store; return its artifact id.

    Args:
        from_: the calling project (the requester).
        to:    the target service, by name as listed in packs/bridge_targets.yaml.
        intent: what is being asked (e.g. "automl", "fetch-prompt").
        data_ref: a file:// or path reference to the payload data. Optional — a
            stdout/fetch target (e.g. a prompt server) consumes no input data.
        params: free-form request parameters (e.g. {"target": ..., "task": ...}).
    """
    path = Path(store_path) if store_path else DEFAULT_REQUEST_STORE
    store = ArtifactStore.from_log(path)

    source_ref = f"{from_}://request/{intent}/{int(time.time() * 1000)}"
    payload = {
        "from": from_,
        "to": to,
        "intent": intent,
        "data_ref": data_ref,
        "params": dict(params or {}),
        "note": note,
        "requested_at": _utc_now(),
    }
    provenance = Provenance(
        agent="OmliClient",
        pack_name="bridge",
        pack_version="0.1.0",
        source_refs=(source_ref,),
    )
    artifact = new_artifact("CanonicalInput", payload, provenance)
    store.write(artifact)
    return artifact.id
