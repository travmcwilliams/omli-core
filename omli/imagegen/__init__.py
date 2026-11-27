"""Image generation over the Google Generative Language API, with the spend governed.

Job: turn a prompt into image files, and never let that happen without (a) a cost
estimate the caller saw first and (b) an append-only record of what was actually spent.

The seam this subsystem defends is that **an estimate is not a record**. Google prices
images by output tokens, and the published per-resolution token counts have been
observed to under-report what is actually billed. So the flow is deliberately two-sided,
which is the same shape as the gate sandwich (Primitive 2):

    estimate (pre-gate, may BLOCK)  ->  API call  ->  reconcile + append (post-gate)

Nothing here names a model, a price, or a directory: models and prices come from the
Model Registry (`omli/models/registry.py`), operating knobs from `packs/imagegen.yaml`,
and the endpoint + credential from the Connection Registry. This module is the generic
machinery only (Primitive 1).

Layout:
    pricing.py  estimate / reconcile — pure arithmetic over registry pricing data
    gates.py    deterministic pre- and post-call gates (the spend cap lives here)
    client.py   the HOSTED backend: the HTTP call; the API key arrives via an injected
                resolver, never read here
    local.py    the LOCAL backend: bridges to a diffusers model in a dedicated CUDA venv
                via a subprocess, because the OMLi interpreter is CPU-only torch
    runner_diffusers.py  runs INSIDE that venv (never imported by OMLi); exchanges JSON
    ledger.py   append-only JSONL spend ledger (Primitive 4: append, never mutate)
    __main__.py CLI: python -m omli.imagegen — dispatches to client (google-genai) or
                local (local-diffusers) by the registry entry's provider_kind

Two backends, one governed flow. A hosted model spends money (estimate -> gate -> HTTP ->
reconcile); a local model spends none (request-gate -> subprocess -> $0 ledger row). Both
wrap the model call in the same pre/post gate sandwich and record every run to the same
append-only ledger, so `--usage` is a complete history regardless of backend.
"""
