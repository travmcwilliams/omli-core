"""Classify a dropped file into a full AIMLi entity stamp — the gate sandwich (Primitive 2).

  pre  : fill the deterministic fields with NO model (name, owner, source, lineage, stage,
         status, dates); pre-scan the text for CUI/PII markers; compute deterministic tag
         candidates from the Tag Registry's match_hints; assemble the closed vocabularies.
  call : exactly one generate() — the local Ollama seam (no Claude API) — proposing only the
         interpretive fields (Entity_Type, Purpose, ..., a Sensitivity SUGGESTION, tags from the
         closed registry set).
  post : schema.coerce validates enums, clamps lengths, and drops any tag not already approved
         in the registry; Sensitivity can only ESCALATE from the conservative default (never
         coarsen the floor); provenance (model + schema + tag-registry versions) is stamped.

Pure and synchronous: the model call is an injectable seam, so the gates are unit-testable
without HTTP or a live model. If the model is unreachable or returns junk, a deterministic
offline stamp is produced so a drop always yields a valid, editable suggestion (Primitive 5).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Iterable, Optional

from omli.dump.schema import EntitySchema, load_schema
from omli.dump.tags import TagRegistryView, load_registry_view

Generate = Callable[[str], str]

_DEFAULT_MODEL = "llama3.1:8b"

# Sensitivity floor ordering — a suggestion may only raise it, never lower it.
# Public on purpose: omli.dump.redact imports this at serve time so the codebase
# has exactly one sensitivity ladder (never duplicated).
SENSITIVITY_ORDER: tuple[str, ...] = (
    "Public", "Internal", "Confidential", "CUI", "PII", "Restricted",
)
_SENSITIVITY_ORDER = SENSITIVITY_ORDER

# Cheap deterministic markers that justify escalating the sensitivity SUGGESTION.
_CUI_RE = re.compile(r"\b(CUI|controlled unclassified|ITAR|EAR99|FOUO|noforn)\b", re.I)
_PII_RE = re.compile(r"\b(\d{3}-\d{2}-\d{4}|social security|passport no|date of birth|\bDOB\b)\b", re.I)


def _default_generate() -> Generate:
    from omli.models.ollama import OllamaModel
    return OllamaModel(model=_DEFAULT_MODEL).generate


def _lineage_id(filename: str, size: int, now_iso: str) -> str:
    seed = f"{filename}|{size}|{now_iso}".encode("utf-8")
    return "lin-" + hashlib.sha1(seed).hexdigest()[:12]


def _prescan_sensitivity(text: str) -> str:
    if _PII_RE.search(text or ""):
        return "PII"
    if _CUI_RE.search(text or ""):
        return "CUI"
    return "Public"        # no signal; the default floor still applies


def _raise_sensitivity(*candidates: str) -> str:
    best = 0
    for c in candidates:
        if c in _SENSITIVITY_ORDER:
            best = max(best, _SENSITIVITY_ORDER.index(c))
    return _SENSITIVITY_ORDER[best]


def _extract_json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        obj = json.loads(raw)
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _build_prompt(filename: str, mime: str, entity_type_default: str,
                  entity_types: tuple[str, ...], sens_enum: tuple[str, ...],
                  ail_enum: tuple[str, ...], allowed_tags: list[str],
                  suggested_tags: list[str], text_preview: str) -> str:
    content = text_preview.strip() or f"(no text extracted; classify from the filename '{filename}' and type '{mime}')"
    tags_line = ", ".join(allowed_tags) or "(none defined)"
    seed = ", ".join(suggested_tags) or "(none)"
    return (
        "You are a metadata classifier inside OMLi, a local-first AI platform. A file was just "
        "dropped onto a mind map. Read it and propose an entity stamp for it.\n\n"
        f"FILENAME: {filename}\nMIME: {mime or 'unknown'}\n"
        f"SUGGESTED Entity_Type (from the file type): {entity_type_default}\n\n"
        f"CONTENT (may be truncated):\n{content[:3500]}\n\n"
        "Reply with ONLY a JSON object with these keys:\n"
        f'  "Entity_Type"          - exactly one of: {", ".join(entity_types)}\n'
        '  "Purpose"              - one sentence: what this file is for (max 30 words)\n'
        '  "Process_Logic"        - one phrase: what it does / contains (max 40 words)\n'
        '  "Output"               - one phrase: what it produces or represents (max 30 words)\n'
        '  "First_Principles_Root"- the root objective this traces to (max 30 words)\n'
        f'  "AI_Enhancement_Level" - one of: {", ".join(ail_enum)}\n'
        f'  "Sensitivity"          - one of: {", ".join(sens_enum)} (be conservative; only raise it '
        "if the content clearly warrants it)\n"
        f'  "Tags_Terms"           - an array chosen ONLY from this approved set: [{tags_line}]. '
        f"Likely matches: [{seed}]. Use [] if none fit. Do not invent tags.\n"
        'Example: {"Entity_Type":"Dataset","Purpose":"Quarterly sales export for the pricing model",'
        '"Process_Logic":"CSV of orders by region","Output":"training features",'
        '"First_Principles_Root":"Measure regional demand","AI_Enhancement_Level":"Assisted",'
        '"Sensitivity":"Internal","Tags_Terms":[]}\n'
        "JSON:"
    )


def classify_drop(
    *,
    filename: str,
    mime: str = "",
    size: int = 0,
    text_preview: str = "",
    entity_type_default: str = "Document",
    owner: str = "",
    now_iso: str = "",
    entity_type_hint: str = "",
    pod: str = "",
    hint_tags: Iterable[str] = (),
    sensitivity_floor: str = "",
    generate: Optional[Generate] = None,
    schema: Optional[EntitySchema] = None,
    tags_view: Optional[TagRegistryView] = None,
) -> dict[str, Any]:
    """Return a validated 20-field entity stamp (a SUGGESTION) for a dropped file.

    The ``entity_type_hint`` / ``pod`` / ``hint_tags`` / ``sensitivity_floor`` args are the
    optional "get started" pills a human picks at intake. They only ever *tighten* the result
    — a chosen tag must still be in the approved registry, and ``sensitivity_floor`` can only
    RAISE the sensitivity, never lower it. A human pick wins over the model's guess (P5).
    """
    schema = schema or load_schema()
    tags_view = tags_view if tags_view is not None else load_registry_view()

    # --- PRE-GATE: deterministic fields (no model) ---
    deterministic: dict[str, Any] = {
        "Entity_Name": filename,
        "Input": f"{filename} ({mime or 'unknown'}, {size} bytes)",
        "Owner": owner or schema.defaults.get("Owner", "unassigned"),
        "Source_System": schema.defaults.get("Source_System", "OMLi mind-dump"),
        "Lineage_ID": _lineage_id(filename, size, now_iso),
        "AIMLi_Loop_Stage": schema.defaults.get("AIMLi_Loop_Stage", "Observe"),
        "Status": schema.defaults.get("Status", "Draft"),
        "Visibility": schema.defaults.get("Visibility", "Internal"),
        "Last_Reviewed": (now_iso or "")[:10],
    }
    prescan = _prescan_sensitivity(text_preview)
    allowed = list(tags_view.tag_ids)
    allow_set = set(allowed)
    # human-picked tags lead, but only survive if they're already approved in the registry
    hinted = [t for t in (str(x).strip() for x in hint_tags) if t in allow_set]
    auto = tags_view.suggest(f"{filename} {text_preview}", k=schema.max_tags)
    suggested_tags = list(dict.fromkeys(hinted + auto))[: schema.max_tags]

    # --- MODEL CALL: exactly one generate() proposing the interpretive fields ---
    proposed: dict[str, Any] = {}
    source = "offline"
    try:
        gen = generate or _default_generate()
        completion = gen(_build_prompt(
            filename, mime, entity_type_default, schema.entity_types,
            schema.enums.get("Sensitivity", ()), schema.enums.get("AI_Enhancement_Level", ()),
            allowed, suggested_tags, text_preview,
        ))
        proposed = _extract_json_object(completion)
        if proposed:
            source = "ollama"
    except Exception:
        proposed = {}

    # deterministic fallbacks for the interpretive fields when the model is silent
    fallback = {
        "Entity_Type": entity_type_default,
        "Purpose": f"Dropped {entity_type_default.lower()}: {filename}",
        "AI_Enhancement_Level": schema.defaults.get("AI_Enhancement_Level", "Assisted"),
        "Tags_Terms": suggested_tags,
    }
    merged = {**fallback, **{k: v for k, v in proposed.items() if v not in (None, "", [])}}

    # --- POST-GATE: enum-validate, clamp, tag allow-list, required floor ---
    stamp = schema.coerce(merged, allowed_tags=allowed)
    if stamp["Entity_Type"] in ("", "TBD"):        # model's type was invalid -> the filetype default
        stamp["Entity_Type"] = entity_type_default

    # Sensitivity can only ESCALATE from the conservative default (never coarsen the floor).
    # A human's sensitivity_floor pill is just one more candidate — it can raise, never lower.
    stamp["Sensitivity"] = _raise_sensitivity(
        schema.defaults.get("Sensitivity", "Internal"),
        prescan,
        str(proposed.get("Sensitivity", "")),
        sensitivity_floor,
    )
    stamp.update(deterministic)                     # deterministic fields always win
    stamp["Status"] = schema.defaults.get("Status", "Draft")

    # --- Human "get started" hints override the model's guess (Primitive 5) ---
    if entity_type_hint and entity_type_hint in schema.entity_types:
        stamp["Entity_Type"] = entity_type_hint
    if hinted:                                       # guarantee approved picks survive the post-gate
        stamp["Tags_Terms"] = list(
            dict.fromkeys(hinted + list(stamp.get("Tags_Terms") or []))
        )[: schema.max_tags]
    if pod:
        stamp["Pod"] = pod[: schema.clamp.get("Entity_Name", 120)]
        link = f"project:{pod}"
        stamp["Linked_Entities"] = [link] + [
            x for x in (stamp.get("Linked_Entities") or []) if x != link
        ]

    stamp["_provenance"] = {
        "source": source,
        "schema_version": schema.schema_version,
        "tag_registry_version": tags_view.registry_version,
        "model_id": _DEFAULT_MODEL if source == "ollama" else "",
        "escalated": stamp["Sensitivity"] not in ("Public", "Internal"),
        "hints": {
            "entity_type": entity_type_hint or "",
            "pod": pod or "",
            "tags": hinted,
            "sensitivity_floor": sensitivity_floor or "",
        },
    }
    return stamp
