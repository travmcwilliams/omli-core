"""`omli.msprovision` — Microsoft-platform provisioning generator (Layer A).

Generic, Microsoft-*format* adapter code that turns a single Microsoft-agnostic desired
state (the IR) into the definitions Microsoft 365 needs — Dataverse tables, SharePoint
lists/sites, Power Automate flows, and Power Apps — validates them against Microsoft's
naming/type constraints STATICALLY, checks cross-surface referential integrity OFFLINE,
and computes a dry-run diff. Nothing here calls a tenant; the apply half is Layer B.

Primitive posture (see repo CLAUDE.md):
- P1 seam. This package holds only the *mechanism* (IR -> emit -> validate -> dryrun).
  Every concrete Microsoft rule (naming regex, length caps, reserved words, agnostic->
  Microsoft type maps) is DATA in `packs/ms_platform_profile.*.yaml`, loaded via
  `profile.py`. Format-adapter identifiers (the emitter names "dataverse"/"sharepoint")
  live in code the same way `omli/models/` names its "ollama" adapter — that is not a
  domain string. No vertical/business term ever appears here; the desired-state DATA
  (which tables a given customer wants) is project config, not code.
- P3/P4. The desired state rides in a `Spec` artifact payload and the dry-run diff in a
  `WorkResult` payload — existing kinds, no new spine type (see `chain.py`).
- The generators are deterministic (no LLM), so there is no model to sandwich here; the
  gate sandwich applies only if/when an LLM authors the IR upstream.
"""

from __future__ import annotations
