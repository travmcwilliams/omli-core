"""Workload orchestration planner — match a local workload to the best execution config
for THIS host, with the reasoning shown.

Generic by construction (Primitive 1): every hardware fact and every rule lives in
`packs/workload_optimization.yaml`; this module only *evaluates* them. It classifies the
probed GPU into a hardware class, then for each local model resolves its workload family's
base config plus every rule whose `when` matches the host traits — accumulating both the
resolved knobs and the human-readable `why` for each. It PICKS from governed rules and never
invents one (Primitive 5).

Read-only and best-effort: a missing pack, an unprobeable GPU, or an unknown adapter each
degrade to a clear, non-raising result so the dashboard always renders.

The measured side (predicted vs actual gen time / VRAM) is read from the imagegen ledger,
so the panel shows not just the plan but whether reality matched it.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

_REPO = Path(__file__).resolve().parents[2]
PACK_PATH: Path = _REPO / "packs" / "workload_optimization.yaml"
REGISTRY_PATH: Path = _REPO / "packs" / "model_registry.example.yaml"
IMAGEGEN_PACK: Path = _REPO / "packs" / "imagegen.yaml"

# Comparison suffixes a rule `when` key may carry: trait <suffix> value.
_COMPARATORS = ("_lte", "_gte")


def load_pack(path: Optional[Path] = None) -> dict:
    p = path or PACK_PATH
    try:
        with open(p, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except OSError:
        return {}


def classify_host(gpu_name: str, pack: Mapping[str, Any]) -> dict:
    """Return the first hardware class whose `match` accepts this GPU name.

    Match keys: `name_contains` (case-insensitive substring), `name_regex`, or empty {}
    (always). The empty-match `default` class must be listed last as the fallback.
    """
    name = gpu_name or ""
    for hc in pack.get("hardware_classes") or []:
        match = hc.get("match") or {}
        if not match:  # empty match -> default fallback
            return hc
        contains = match.get("name_contains")
        if contains and contains.lower() in name.lower():
            return hc
        rx = match.get("name_regex")
        if rx:
            try:
                if re.search(rx, name):
                    return hc
            except re.error:
                continue
    return {"id": "unknown", "label": "Unknown", "traits": {}, "notes": []}


def _trait_matches(traits: Mapping[str, Any], when: Mapping[str, Any]) -> bool:
    """Every key in `when` must hold against `traits`. Supports `_lte` / `_gte` suffixes."""
    for key, want in when.items():
        base, op = key, "eq"
        for suffix in _COMPARATORS:
            if key.endswith(suffix):
                base, op = key[: -len(suffix)], suffix[1:]
                break
        have = traits.get(base)
        if op == "eq":
            if have != want:
                return False
        elif have is None:
            return False
        elif op == "lte" and not (have <= want):
            return False
        elif op == "gte" and not (have >= want):
            return False
    return True


def contention(working_set_gb: Optional[float], free_vram_gb: Optional[float],
               margin_gb: float = 0.6) -> dict:
    """Live verdict on whether a workload fits the card RIGHT NOW.

    The config plan is hardware-CLASS determined and stable; this is the separate LIVE
    overlay. A job that fits TOTAL VRAM can still spill when another process holds the card
    — which is the measured 80s→150s gap. Verdict:
      * fits          — free VRAM covers the working set with margin to spare
      * tight         — free is within `margin_gb` of the working set; may spill (~2x slower)
      * insufficient  — free is below (working set − margin); will spill hard / risk OOM
      * unknown       — no live reading or no measured working set
    """
    if working_set_gb is None or free_vram_gb is None:
        return {"verdict": "unknown", "free_gb": free_vram_gb, "working_set_gb": working_set_gb,
                "advice": "no live VRAM reading" if free_vram_gb is None else "working set not measured"}
    free = round(float(free_vram_gb), 1)
    need = float(working_set_gb)
    if free >= need:
        v, advice = "fits", "the card has room for this now"
    elif free >= need - margin_gb:
        v, advice = "tight", (f"only {free:.1f} GB free vs a {need:.1f} GB working set — this will "
                              f"spill to shared RAM and run ~2x slower; free the GPU or --wait-for-vram")
    else:
        v, advice = "insufficient", (f"{free:.1f} GB free vs {need:.1f} GB needed — this will spill "
                                     f"hard or OOM; free the GPU or --wait-for-vram before running")
    return {"verdict": v, "free_gb": free, "working_set_gb": need, "advice": advice}


def resolve_downgrade(family: Mapping[str, Any], free_vram_gb: Optional[float]) -> Optional[dict]:
    """Pick a lighter config rung when the primary working set won't fit free VRAM.

    Auto-downgrade is the action half of contention: rather than warn and spill, fall to a
    config that fits. The lever is a family's `downgrades` ladder (ordered heaviest→lightest,
    each with a MEASURED working set) — walk it and take the heaviest rung that fits the card
    right now. Returns None when the primary already fits, when there is no live reading, or
    when the family has no ladder. When even the lightest rung exceeds free VRAM, returns it
    anyway with fits=False, so the caller can still run the smallest config and say so.
    """
    if free_vram_gb is None:
        return None
    primary_ws = family.get("working_set_gb")
    if primary_ws is None or float(free_vram_gb) >= float(primary_ws):
        return None                                  # the primary fits — no downgrade
    ladder = family.get("downgrades") or []
    if not ladder:
        return None
    for rung in ladder:                              # heaviest→lightest
        ws = rung.get("working_set_gb")
        if ws is not None and float(free_vram_gb) >= float(ws):
            return {"applied": True, "fits": True, "rung_id": rung.get("id"),
                    "set": dict(rung.get("set") or {}), "working_set_gb": ws,
                    "why": rung.get("why", "")}
    lightest = ladder[-1]
    return {"applied": True, "fits": False, "rung_id": lightest.get("id"),
            "set": dict(lightest.get("set") or {}), "working_set_gb": lightest.get("working_set_gb"),
            "why": (lightest.get("why", "") + " — but even this exceeds free VRAM; it will still spill")}


def _family_for(adapter: str, pack: Mapping[str, Any]) -> Optional[tuple[str, dict]]:
    for fam_id, fam in (pack.get("workload_families") or {}).items():
        if adapter in (fam.get("adapters") or []):
            return fam_id, fam
    return None


def plan_for(adapter: str, traits: Mapping[str, Any], pack: Mapping[str, Any]) -> dict:
    """Resolve the execution plan for one workload family on this host.

    Returns {family, label, config, reasons[]}. `config` is base overlaid by every matching
    rule's `set` (in order, later wins); `reasons` is the ordered `why` of each rule that
    fired — the explanation the dashboard shows.
    """
    found = _family_for(adapter, pack)
    if found is None:
        return {"family": None, "label": adapter, "config": {}, "reasons": [],
                "note": f"no workload family maps adapter {adapter!r}"}
    fam_id, fam = found
    config = dict(fam.get("base") or {})
    reasons: list[dict] = []
    for rule in fam.get("rules") or []:
        if _trait_matches(traits, rule.get("when") or {}):
            config.update(rule.get("set") or {})
            reasons.append({"set": rule.get("set") or {}, "why": rule.get("why", "")})
    return {"family": fam_id, "label": fam.get("label", fam_id), "config": config,
            "reasons": reasons}


def _measured_by_model(ledger_path: Path) -> dict:
    """Latest measured gen_s / peak per model, from the imagegen ledger (best-effort)."""
    out: dict[str, dict] = {}
    try:
        from omli.imagegen import ledger  # local import: viz must load without imagegen present
        for row in ledger.read(ledger_path):
            actual = row.get("actual") or {}
            note = str(actual.get("note", ""))
            mid = row.get("model_id")
            if not mid:
                continue
            # gen_s is embedded in the local runner's note (e.g. "gen_s=[79.7]"); best-effort parse
            m = re.search(r"gen_s=\[([\d.,\s]+)\]", note)
            gen_s = None
            if m:
                nums = [float(x) for x in m.group(1).split(",") if x.strip()]
                gen_s = round(sum(nums) / len(nums), 1) if nums else None
            out[mid] = {"gen_s": gen_s, "usd": actual.get("usd"), "at": row.get("at", "")}
    except Exception:
        pass
    return out


def orchestration(gpu_name: str = "", vram_gb: Optional[float] = None,
                  free_vram_gb: Optional[float] = None,
                  pack_path: Optional[Path] = None,
                  registry_path: Optional[Path] = None) -> dict:
    """The full orchestration picture for the dashboard: host class + a plan per local model.

    Only LOCAL models (provider_kind local-*) get a plan — hosted models run on someone
    else's hardware, so there is nothing to optimize here. Every plan carries its reasoning,
    the measured gen time where the ledger has it, and a LIVE contention verdict (does its
    working set fit the free VRAM right now).
    """
    pack = load_pack(pack_path)
    hc = classify_host(gpu_name, pack)
    traits = dict(hc.get("traits") or {})
    # A live VRAM reading refines the class's nominal figure when we have one.
    if vram_gb is not None:
        traits["vram_gb"] = round(float(vram_gb), 1)
    margin = float((pack.get("contention") or {}).get("spill_margin_gb", 0.6))

    ledger_path = None
    try:
        with open(IMAGEGEN_PACK, "r", encoding="utf-8") as h:
            ledger_path = _REPO / ((yaml.safe_load(h) or {}).get("ledger") or {}).get(
                "path", "var/imagegen/spend.jsonl")
    except OSError:
        pass
    measured = _measured_by_model(ledger_path) if ledger_path else {}

    plans: list[dict] = []
    try:
        from omli.models.registry import load_registry
        reg = load_registry(registry_path or REGISTRY_PATH)
        for e in reg:
            if not e.provider_kind.startswith("local-"):
                continue
            plan = plan_for(e.adapter, traits, pack)
            plan["model_id"] = e.model_id
            plan["display"] = e.display_name
            plan["measured"] = measured.get(e.model_id)
            fam = _family_for(e.adapter, pack)
            ws = fam[1].get("working_set_gb") if fam else None
            plan["contention"] = contention(ws, free_vram_gb, margin)
            plan["downgrade"] = resolve_downgrade(fam[1], free_vram_gb) if fam else None
            plans.append(plan)
    except Exception as exc:  # registry load must not break the panel
        return {"ok": False, "error": str(exc)[:200], "host_class": hc, "plans": []}

    return {
        "ok": True,
        "host_class": {"id": hc.get("id"), "label": hc.get("label"),
                       "traits": traits, "notes": hc.get("notes") or []},
        "gpu_name": gpu_name,
        "free_vram_gb": (round(float(free_vram_gb), 1) if free_vram_gb is not None else None),
        "plans": plans,
    }
