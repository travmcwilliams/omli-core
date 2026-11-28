"""Radiator view-model — compressed topology over the existing fleet.

Layer B, read-only. The pack owns every hex, threshold, and selection limit
(Primitive 1). This module owns the *shape* of a tile and the flow template:
nodes plus de-duplicated sequential edges. It writes nothing and calls no model.

Grounded in gitviz research (``ci_20260807_gitviz_001``): selection beats
layout, one channel one meaning, flow encoding, compression as the feature.
Does not replace the orbit floor.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml

from omli.artifacts.schema import ARTIFACT_KINDS

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_PACK = _REPO / "packs" / "radiator.yaml"
_ARTIFACTS = _REPO / "var" / "artifacts.jsonl"


class RadiatorError(ValueError):
    """Pack unusable — fail loud rather than invent colors."""


@dataclass(frozen=True)
class FillStyle:
    state: str
    hex: str
    label: str
    meaning: str


@dataclass(frozen=True)
class Badge:
    id: str
    glyph: str
    label: str
    meaning: str


@dataclass(frozen=True)
class RadiatorPack:
    pack_id: str
    pack_version: str
    working_set: int
    artifact_tail: int
    stale_days: float
    fill_priority: tuple[str, ...]
    fills: Mapping[str, FillStyle]
    badges: Mapping[str, Badge]
    chain_kinds: tuple[str, ...]


def load_radiator_pack(path: str | Path | None = None) -> RadiatorPack:
    p = Path(path) if path is not None else DEFAULT_PACK
    if not p.is_file():
        raise RadiatorError(f"pack not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise RadiatorError("pack root must be a mapping")
    meta = raw.get("metadata") or {}
    sel = raw.get("selection") or {}
    thr = raw.get("thresholds") or {}
    channels = raw.get("channels") or {}
    fill_raw = channels.get("fill") or {}
    badge_raw = channels.get("badge") or {}
    if not fill_raw:
        raise RadiatorError("channels.fill must be non-empty")
    fills = {}
    for key, spec in fill_raw.items():
        if not isinstance(spec, Mapping) or not spec.get("hex"):
            raise RadiatorError(f"channels.fill.{key} needs a hex")
        fills[str(key)] = FillStyle(
            state=str(key),
            hex=str(spec["hex"]),
            label=str(spec.get("label") or key),
            meaning=str(spec.get("meaning") or ""),
        )
    badges = {}
    for key, spec in (badge_raw or {}).items():
        if not isinstance(spec, Mapping):
            continue
        badges[str(key)] = Badge(
            id=str(key),
            glyph=str(spec.get("glyph") or ""),
            label=str(spec.get("label") or key),
            meaning=str(spec.get("meaning") or ""),
        )
    kinds = tuple(str(k) for k in (raw.get("chain_kinds") or ARTIFACT_KINDS))
    if not kinds:
        raise RadiatorError("chain_kinds must be non-empty")
    priority = tuple(str(x) for x in (raw.get("fill_priority") or fills.keys()))
    unknown = [s for s in priority if s not in fills]
    if unknown:
        raise RadiatorError(f"fill_priority names missing fills: {unknown}")
    return RadiatorPack(
        pack_id=str(meta.get("pack_id") or "radiator"),
        pack_version=str(meta.get("pack_version") or "0.0.0"),
        working_set=max(1, int(sel.get("working_set") or 12)),
        artifact_tail=max(0, int(sel.get("artifact_tail") or 0)),
        stale_days=float(thr.get("stale_days") or 14),
        fill_priority=priority,
        fills=fills,
        badges=badges,
        chain_kinds=kinds,
    )


def pack_public(pack: RadiatorPack) -> dict[str, Any]:
    """JSON the page needs to paint channels without inventing them."""
    return {
        "pack_id": pack.pack_id,
        "pack_version": pack.pack_version,
        "working_set": pack.working_set,
        "stale_days": pack.stale_days,
        "fill_priority": list(pack.fill_priority),
        "chain_kinds": list(pack.chain_kinds),
        "fills": {
            k: {"hex": v.hex, "label": v.label, "meaning": v.meaning}
            for k, v in pack.fills.items()
        },
        "badges": {
            k: {"glyph": v.glyph, "label": v.label, "meaning": v.meaning}
            for k, v in pack.badges.items()
        },
    }


def sequential_edges(ids: Sequence[str]) -> list[tuple[str, str]]:
    """Time is a free axis — consecutive pairs only. No layout engine."""
    return [(ids[i], ids[i + 1]) for i in range(len(ids) - 1)]


def dedupe_transitive(edges: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop A→C when A→B and B→C already exist (GitLab CI DAG rule, F-P2-2)."""
    present = {(str(a), str(b)) for a, b in edges if a and b and a != b}
    succ: dict[str, set[str]] = {}
    for a, b in present:
        succ.setdefault(a, set()).add(b)
    kept: list[tuple[str, str]] = []
    for a, b in sorted(present):
        hop = succ.get(a, set())
        if any(b in succ.get(mid, set()) for mid in hop if mid != b):
            continue
        kept.append((a, b))
    return kept


def flow_template(
    node_ids: Sequence[str],
    counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """One visual template: ordered nodes + de-duplicated sequential edges."""
    counts = counts or {}
    nodes = []
    for nid in node_ids:
        n = int(counts.get(nid) or 0)
        nodes.append({"id": nid, "label": nid, "count": n})
    edges = [
        {"from": a, "to": b}
        for a, b in dedupe_transitive(sequential_edges(list(node_ids)))
    ]
    return {"nodes": nodes, "edges": edges}


def classify_fill(
    pack: RadiatorPack,
    *,
    waiting: bool,
    approvable: bool,
    failed: bool,
    stale: bool,
    ci_known_success: bool,
    ci_measured: bool,
) -> FillStyle:
    """Pick exactly one fill. Unmeasured CI cannot become healthy."""
    flags = {
        "waiting": waiting,
        "approvable": approvable,
        "failed": failed,
        "stale": stale,
        "unknown": (not ci_measured) and not waiting and not approvable,
        "healthy": ci_measured and ci_known_success and not stale
        and not waiting and not approvable and not failed,
        "idle": True,
    }
    for name in pack.fill_priority:
        if flags.get(name) and name in pack.fills:
            return pack.fills[name]
    return pack.fills[pack.fill_priority[-1]]


def tile_badges(
    pack: RadiatorPack,
    *,
    waiting: bool,
    approvable: bool,
    ci_measured: bool,
    running: bool,
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if approvable and "needs_gate" in pack.badges:
        b = pack.badges["needs_gate"]
        out.append({"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning})
    if waiting and "waiting" in pack.badges:
        b = pack.badges["waiting"]
        out.append({"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning})
    if not ci_measured and "unknown" in pack.badges:
        b = pack.badges["unknown"]
        out.append({"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning})
    if running and "running" in pack.badges:
        b = pack.badges["running"]
        out.append({"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning})
    return out


def _parse_iso(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def _age_days(ts: Any, now: datetime) -> Optional[float]:
    t = _parse_iso(ts)
    if t is None:
        return None
    return max(0.0, (now - t).total_seconds() / 86400.0)


def _project_from_payload(payload: Mapping[str, Any]) -> Optional[str]:
    for key in ("project", "project_id", "pid"):
        v = payload.get(key)
        if v:
            return str(v)
    return None


def scan_kind_counts(
    path: Path,
    *,
    tail: int,
    kinds: Sequence[str],
) -> dict[str, dict[str, int]]:
    """Newest-N artifact lines → {project_id: {kind: n}}. Missing file → {}."""
    if tail <= 0 or not path.is_file():
        return {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    if tail < len(lines):
        lines = lines[-tail:]
    allowed = set(kinds)
    out: dict[str, dict[str, int]] = {}
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        kind = rec.get("kind")
        if kind not in allowed:
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        pid = _project_from_payload(payload) or "omli"
        bucket = out.setdefault(str(pid), {})
        bucket[str(kind)] = bucket.get(str(kind), 0) + 1
    return out


def _ci_axes(summary: Mapping[str, Any] | None) -> tuple[bool, bool, bool, list[str]]:
    """Return (measured, known_success, failed, stage_keys)."""
    if not summary:
        return False, False, False, []
    status = str(summary.get("status") or "none")
    stages = list(summary.get("stage_keys") or [])
    # Configured pipeline ≠ a measured run. Live pass/fail is not on this path
    # (warehouse/cicd.html says so). Configured → measured=False, so fill is
    # unknown rather than a fabricated healthy.
    measured = False
    last = str(summary.get("last_result") or "").lower()
    if last in {"success", "succeeded", "passed", "ok"}:
        return True, True, False, stages
    if last in {"failure", "failed", "error", "cancelled"}:
        return True, False, True, stages
    return measured, False, False, stages


def assemble_tiles(
    pack: RadiatorPack,
    families: Sequence[Mapping[str, Any]],
    *,
    priority: Sequence[str],
    cicd: Mapping[str, Mapping[str, Any]],
    waiting_ids: set[str],
    approvable_ids: set[str],
    kind_counts: Mapping[str, Mapping[str, int]],
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Pure assembly — tests inject families; the route collects them."""
    now = now or datetime.now(timezone.utc)
    rank = {pid: i for i, pid in enumerate(priority)}
    tiles: list[dict[str, Any]] = []
    for fam in families:
        pid = str(fam.get("id") or "")
        if not pid:
            continue
        summary = cicd.get(pid) or {}
        measured, ok, failed, stages = _ci_axes(summary)
        waiting = pid in waiting_ids
        approvable = pid in approvable_ids
        uses = fam.get("uses")
        # uses is a 30-day count, not a timestamp. Staleness from last_commit / last_ts.
        last_ts = fam.get("last_commit") or fam.get("last_ts") or fam.get("when")
        age = _age_days(last_ts, now)
        stale = (age is not None and age >= pack.stale_days) and not waiting
        running = bool(fam.get("uses")) and not stale
        fill = classify_fill(
            pack,
            waiting=waiting,
            approvable=approvable,
            failed=failed,
            stale=stale,
            ci_known_success=ok,
            ci_measured=measured,
        )
        badges = tile_badges(
            pack,
            waiting=waiting,
            approvable=approvable,
            ci_measured=measured,
            running=running,
        )
        counts = dict(kind_counts.get(pid) or {})
        tiles.append({
            "id": pid,
            "label": str(fam.get("label") or pid),
            "icon": str(fam.get("icon") or "📦"),
            "exists": bool(fam.get("exists", True)),
            "uses": uses,
            "completion": fam.get("completion"),
            "health_label": (fam.get("health") or {}).get("label")
            if isinstance(fam.get("health"), dict) else fam.get("health"),
            "priority_rank": rank.get(pid),
            "age_days": None if age is None else round(age, 2),
            "stale": stale,
            "waiting": waiting,
            "approvable": approvable,
            "ci": {
                "status": summary.get("status") or "none",
                "measured": measured,
                "last_result": summary.get("last_result"),
                "stage_keys": stages,
                "workflows": summary.get("workflows") or 0,
            },
            "fill": {
                "state": fill.state,
                "hex": fill.hex,
                "label": fill.label,
                "meaning": fill.meaning,
            },
            "badges": badges,
            "chain": flow_template(pack.chain_kinds, counts),
            "stages": flow_template(stages) if stages else {"nodes": [], "edges": []},
        })
    tiles.sort(key=_tile_sort)
    return tiles


def _tile_sort(t: Mapping[str, Any]) -> tuple:
    """Working-set order: waiting, then pinned priority, then uses."""
    rank = t.get("priority_rank")
    return (
        0 if t.get("waiting") or t.get("approvable") else 1,
        rank if rank is not None else 10_000,
        -(t.get("uses") or 0),
        str(t.get("label") or "").lower(),
    )


def select_working_set(
    tiles: Sequence[Mapping[str, Any]],
    pack: RadiatorPack,
) -> list[str]:
    """Reduction, not layout. Always keep waiting/approvable, then fill to N."""
    must = [t["id"] for t in tiles if t.get("waiting") or t.get("approvable")]
    rest = [t["id"] for t in tiles if t["id"] not in must]
    cap = pack.working_set
    chosen = must[:cap]
    for pid in rest:
        if len(chosen) >= cap:
            break
        chosen.append(pid)
    return chosen


def build_view(
    pack: RadiatorPack,
    tiles: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    working_ids = select_working_set(tiles, pack)
    working = {t["id"] for t in tiles if t["id"] in working_ids}
    counts = {
        "fleet": len(tiles),
        "working": len(working_ids),
        "waiting": sum(1 for t in tiles if t.get("waiting")),
        "approvable": sum(1 for t in tiles if t.get("approvable")),
        "stale": sum(1 for t in tiles if t.get("stale")),
        "unknown": sum(1 for t in tiles if t.get("fill", {}).get("state") == "unknown"),
    }
    return {
        "pack": pack_public(pack),
        "counts": counts,
        "working_ids": working_ids,
        "tiles": list(tiles),
        "selected": [t["id"] for t in tiles if t["id"] in working],
        "prototype": True,
        "replaces_orbit": False,
        "research": "ci_20260807_gitviz_001",
    }


def snapshot(
    *,
    pack_path: str | Path | None = None,
    artifacts_path: Path | None = None,
) -> dict[str, Any]:
    """Live assembly from existing warehouse collectors. Read-only."""
    pack = load_radiator_pack(pack_path)
    from omli.viz.cicd import cicd_summary
    from omli.viz.priority import get_priority
    from omli.viz.project import _platform_meta
    from omli.viz.topology import build_family_metrics, recent_commits

    last_by: dict[str, str] = {}
    try:
        for row in recent_commits(limit=80, per_project=1).get("projects") or []:
            if row.get("id") and row.get("last_commit"):
                last_by[str(row["id"])] = str(row["last_commit"])
    except Exception:
        last_by = {}

    families = []
    for fam in build_family_metrics():
        pid = fam.get("id")
        if not pid:
            continue
        meta = _platform_meta(pid)
        row = dict(fam)
        row["label"] = meta.get("label") or pid
        row["icon"] = meta.get("icon") or "📦"
        if pid in last_by:
            row["last_commit"] = last_by[pid]
        families.append(row)

    cicd: dict[str, dict[str, Any]] = {}
    for fam in families:
        pid = fam["id"]
        cicd[pid] = cicd_summary(fam.get("path"))

    waiting_ids: set[str] = set()
    approvable_ids: set[str] = set()
    try:
        from omli.artifacts import ArtifactStore
        from omli.viz.decisions import pending_view

        store = ArtifactStore.from_log(_ARTIFACTS)
        for item in pending_view(store):
            payload = item.get("payload") or {}
            pid = _project_from_payload(payload)
            if pid:
                waiting_ids.add(pid)
                approvable_ids.add(pid)
            else:
                # Ungrouped human work still lights the hub tile.
                waiting_ids.add("omli")
                approvable_ids.add("omli")
    except Exception:
        pass

    kinds = scan_kind_counts(
        artifacts_path or _ARTIFACTS,
        tail=pack.artifact_tail,
        kinds=pack.chain_kinds,
    )
    tiles = assemble_tiles(
        pack,
        families,
        priority=get_priority(),
        cicd=cicd,
        waiting_ids=waiting_ids,
        approvable_ids=approvable_ids,
        kind_counts=kinds,
    )
    return build_view(pack, tiles)
