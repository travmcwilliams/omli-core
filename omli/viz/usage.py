"""Token-usage accounting for the Mind's gas-pump meter.

Every real model call emits a `post_gate` event carrying input/output token counts, and the
following `wrote` event names the chain step it produced. The viz server pairs them and
appends one usage record per call to var/token_usage.jsonl (append-only, Primitive 4).

This module owns the record + the aggregation (session totals, by project / model / process,
plus daily and weekly trends). It is a read-only observer — it never drives a run.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from omli.artifacts.schema import ARTIFACT_KINDS

_ROOT = Path(__file__).resolve().parents[2]
USAGE_LOG = _ROOT / "var" / "token_usage.jsonl"

#: How many bars a by-dimension series carries before the rest is folded into an
#: explicit remainder entry. Capping server-side keeps it testable — the surface
#: renders what it is given rather than silently slicing.
SERIES_LIMIT = 6

# Rough cost per 1M tokens (USD), keyed by a substring of the model id. Local models are
# free; only hosted ones cost anything. Tweak as real prices firm up.
_RATES_PER_MTOK = {
    "kimi": 0.60,
    "gpt": 5.00,
    "claude": 6.00,
}


def _rate(model: str) -> float:
    m = (model or "").lower()
    for key, rate in _RATES_PER_MTOK.items():
        if key in m:
            return rate
    return 0.0


def record_usage(*, project: Optional[str], model: Optional[str], step: Optional[str],
                 in_tok: int, out_tok: int, ts: Optional[str] = None,
                 simulated: Optional[bool] = None, ms: Optional[float] = None) -> dict:
    """Append one model-call's token usage. Best-effort: never raises into the caller.

    `simulated` marks a call served by a stand-in rather than real inference. It is
    supplied by the emitter (which knows) rather than inferred from the model id
    here — core never pattern-matches on concrete model names (Primitive 1).
    """
    rec = {
        "ts": ts or datetime.now(timezone.utc).isoformat(),
        "project": project or "(unknown)",
        "model": model or "(unknown)",
        "step": step or "(unknown)",
        "in_tok": int(in_tok or 0),
        "out_tok": int(out_tok or 0),
    }
    if simulated is not None:
        rec["simulated"] = bool(simulated)
    if ms is not None:
        try:
            rec["ms"] = float(ms)
        except (TypeError, ValueError):
            pass
    try:
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass
    return rec


def _read() -> list[dict]:
    if not USAGE_LOG.exists():
        return []
    out = []
    for ln in USAGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


#: Key used for the explicit remainder bucket when a series is capped. A capped
#: series must SAY it was capped — a silently truncated list reads as "this is
#: everything", which is how a rare-but-real step disappears from the floor.
OTHER_KEY = "(other)"


def _bucket(
    records: list[dict],
    key: str,
    *,
    limit: Optional[int] = None,
    order: Optional[tuple[str, ...]] = None,
) -> list[dict]:
    """Aggregate records by `key`.

    `order` pins leading entries to a fixed sequence (the artifact chain), with
    anything unrecognised following by descending total. Without it, ordering is
    by descending total as before.

    `limit` caps the series, folding everything beyond it into one explicit
    OTHER_KEY entry carrying a `folded` count. Nothing is ever dropped silently.
    """
    agg: dict[str, dict] = {}
    for r in records:
        k = r.get(key) or "(unknown)"
        b = agg.setdefault(k, {"key": k, "in": 0, "out": 0, "total": 0, "calls": 0})
        b["in"] += r.get("in_tok", 0)
        b["out"] += r.get("out_tok", 0)
        b["total"] += r.get("in_tok", 0) + r.get("out_tok", 0)
        b["calls"] += 1

    by_total = sorted(agg.values(), key=lambda b: -b["total"])
    if order:
        rank = {k: i for i, k in enumerate(order)}
        # Chain members first in chain order; everything else after, by total.
        rows = sorted(
            by_total,
            key=lambda b: (rank.get(b["key"], len(rank)),),
        )
    else:
        rows = by_total

    if limit is None or len(rows) <= limit:
        return rows

    head, tail = rows[:limit], rows[limit:]
    head.append({
        "key": OTHER_KEY,
        "in": sum(b["in"] for b in tail),
        "out": sum(b["out"] for b in tail),
        "total": sum(b["total"] for b in tail),
        "calls": sum(b["calls"] for b in tail),
        "folded": len(tail),
    })
    return head


def _iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _is_simulated(rec: dict) -> bool:
    return bool(rec.get("simulated"))


def build_usage(daily_days: int = 14, weekly_weeks: int = 8, *,
                include_simulated: bool = True) -> dict[str, Any]:
    """Aggregate the usage log into totals + by-dimension + daily/weekly trends.

    `include_simulated=False` drops calls the emitter marked as served by a
    stand-in. The S3 latency baseline found 99.8% of the event stream was
    simulated, so pooling it with real inference is how a panel lies quietly.

    Records with zero total tokens are kept OUT of the by-* bars but reported in
    `unaccounted`: a zero-token row is not a real bar, and silently dropping it
    would hide a genuine accounting hole (hosted-model calls that logged no
    token counts) instead of surfacing it.
    """
    all_records = _read()
    if not include_simulated:
        all_records = [r for r in all_records if not _is_simulated(r)]

    records = [r for r in all_records
               if (r.get("in_tok", 0) + r.get("out_tok", 0)) > 0]
    zero = [r for r in all_records
            if (r.get("in_tok", 0) + r.get("out_tok", 0)) <= 0]

    tot_in = sum(r.get("in_tok", 0) for r in records)
    tot_out = sum(r.get("out_tok", 0) for r in records)
    est_cost = sum((r.get("in_tok", 0) + r.get("out_tok", 0)) / 1e6 * _rate(r.get("model", ""))
                   for r in records)

    # daily series (UTC date), zero-filled for the last `daily_days`
    today = datetime.now(timezone.utc).date()
    day_tot: dict[str, dict] = {}
    week_tot: dict[str, int] = {}
    for r in records:
        ts = r.get("ts", "")
        try:
            d = datetime.fromisoformat(ts).date()
        except ValueError:
            continue
        ds = d.isoformat()
        db = day_tot.setdefault(ds, {"in": 0, "out": 0})
        db["in"] += r.get("in_tok", 0)
        db["out"] += r.get("out_tok", 0)
        wk = _iso_week(d)
        week_tot[wk] = week_tot.get(wk, 0) + r.get("in_tok", 0) + r.get("out_tok", 0)

    daily = []
    for i in range(daily_days - 1, -1, -1):
        d = today - timedelta(days=i)
        ds = d.isoformat()
        b = day_tot.get(ds, {"in": 0, "out": 0})
        daily.append({"date": ds, "in": b["in"], "out": b["out"],
                      "total": b["in"] + b["out"]})

    weekly = []
    for i in range(weekly_weeks - 1, -1, -1):
        wd = today - timedelta(weeks=i)
        wk = _iso_week(wd)
        weekly.append({"week": wk, "total": week_tot.get(wk, 0)})

    stamps = sorted(r.get("ts", "") for r in records if r.get("ts"))

    return {
        "totals": {"in": tot_in, "out": tot_out, "total": tot_in + tot_out,
                   "calls": len(records), "est_cost": round(est_cost, 4)},
        # Calls that logged no tokens at all. Reported as a count rather than
        # rendered as empty bars — these are an accounting gap to close, not usage.
        "unaccounted": {
            "calls": len(zero),
            "models": sorted({r.get("model") or "(unknown)" for r in zero}),
            "steps": sorted({r.get("step") or "(unknown)" for r in zero}),
        },
        "simulated_calls": sum(1 for r in all_records if _is_simulated(r)),
        # What the by_* series and totals actually cover. These are cumulative over
        # the whole log, NOT the current session — the surface must render this
        # rather than assert a scope of its own, so label and data cannot diverge.
        "window": {
            "scope": "all-time",
            "first": stamps[0] if stamps else None,
            "last": stamps[-1] if stamps else None,
        },
        "by_project": _bucket(records, "project", limit=SERIES_LIMIT),
        "by_model": _bucket(records, "model", limit=SERIES_LIMIT),
        # Chain order, not magnitude order: this panel describes the artifact chain,
        # and sorting it by size invites reading a cheap step as a skipped one.
        "by_process": _bucket(records, "step", limit=SERIES_LIMIT, order=ARTIFACT_KINDS),
        "daily": daily,
        "weekly": weekly,
        "windows": windowed_usage(records),
    }


SPRINT_DAYS = 14


def _parse_ts(ts: str) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def _percentile(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    ys = sorted(xs)
    if len(ys) == 1:
        return float(ys[0])
    k = (len(ys) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(ys) - 1)
    return float(ys[lo] + (ys[hi] - ys[lo]) * (k - lo))


def windowed_usage(records: Optional[list[dict]] = None, *,
                   now: Optional[datetime] = None) -> dict[str, Any]:
    """in/out totals + tok/s p50/p95 for day / week / sprint windows.

    Same JSONL — no new log. ``tok_per_s`` is computed only from records that
    carry ``ms`` (end-to-end invoke wall-clock). Records without duration still
    count toward token totals; their rate bucket reports ``n: 0``.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if records is None:
        records = [r for r in _read()
                   if (r.get("in_tok", 0) + r.get("out_tok", 0)) > 0]
    spans = {
        "day": timedelta(days=1),
        "week": timedelta(days=7),
        "sprint": timedelta(days=SPRINT_DAYS),
    }
    out: dict[str, Any] = {}
    for name, span in spans.items():
        start = now - span
        rows: list[dict] = []
        rates: list[float] = []
        for r in records:
            t = _parse_ts(str(r.get("ts") or ""))
            if t is None or t < start:
                continue
            rows.append(r)
            try:
                ms = float(r.get("ms") or 0)
            except (TypeError, ValueError):
                ms = 0.0
            toks = (r.get("in_tok", 0) or 0) + (r.get("out_tok", 0) or 0)
            if ms > 0 and toks > 0:
                rates.append(toks / (ms / 1000.0))
        inn = sum(r.get("in_tok", 0) or 0 for r in rows)
        ott = sum(r.get("out_tok", 0) or 0 for r in rows)
        out[name] = {
            "in": inn,
            "out": ott,
            "total": inn + ott,
            "calls": len(rows),
            "tok_per_s": {
                "p50": round(_percentile(rates, 0.50), 2),
                "p95": round(_percentile(rates, 0.95), 2),
                "n": len(rates),
            },
        }
    return out
