"""Log status — the live and historical health of the hub's logging, as data.

Two views over the same facts:

- ``live_status`` answers "is logging healthy RIGHT NOW": is the 1 Hz heartbeat fresh
  (i.e. is OMLi writing every second, the enforced rule), what is the current request
  rate, how stale is each source file, is anything under var/ log-shaped but uncollected,
  and how far behind the database is (file mtime vs last ingest).
- ``history`` answers "what has logging looked like over time": records per day, per-hour
  volume for the recent window, per-source totals and spans, and the embedding-pipeline
  state (corpus chunks / vectors built).

Both are pure reads (filesystem stat + tail + SQLite) — cheap enough to poll.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from omli.logdb.db import LogDB
from omli.logdb.sources import coverage, discover_sources

# Heartbeat freshness thresholds (seconds). At 1 Hz, 5s of silence is already suspicious;
# past 30s the server is treated as not writing.
_BEAT_OK_S = 5.0
_BEAT_STALE_S = 30.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _tail_json(path: Path, want_event: Optional[str] = None,
               tail_bytes: int = 65536) -> Optional[dict]:
    """The last JSON row (optionally the last with a given event) of a JSONL file,
    reading only the file's tail so multi-MB runtime logs stay cheap to poll."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - tail_bytes))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (want_event is None or row.get("event") == want_event):
            return row
    return None


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def heartbeat_status(var_dir: Path) -> Dict[str, Any]:
    """Freshness of the 1 Hz runtime heartbeat — the 'writing every second' check."""
    run_dir = var_dir / "runtime"
    files = sorted(run_dir.glob("*.jsonl")) if run_dir.exists() else []
    if not files:
        return {"state": "never", "age_s": None, "beat": None,
                "note": "no runtime log yet — start the server to begin heartbeating"}
    beat = _tail_json(files[-1], want_event="heartbeat")
    if beat is None:
        return {"state": "down", "age_s": None, "beat": None,
                "note": "runtime file exists but holds no heartbeat rows"}
    ts = _parse_iso(beat.get("ts"))
    age = (_utcnow() - ts).total_seconds() if ts else None
    if age is None or age > _BEAT_STALE_S:
        state = "down"
    elif age > _BEAT_OK_S:
        state = "stale"
    else:
        state = "beating"
    return {"state": state, "age_s": round(age, 1) if age is not None else None,
            "beat": beat, "note": ""}


def live_status(var_dir: Path, db_path: Path) -> Dict[str, Any]:
    """Everything the live half of the status page shows, in one poll."""
    now = _utcnow().timestamp()
    hb = heartbeat_status(var_dir)

    db_exists = db_path.exists()
    ingested: Dict[str, dict] = {}
    total_records = 0
    if db_exists:
        with LogDB(db_path) as db:
            total_records = db.count()
            for r in db.query("SELECT * FROM sources"):
                ingested[r["source"]] = dict(r)

    sources: List[dict] = []
    behind = 0
    for p in discover_sources(var_dir):
        rel = p.relative_to(var_dir).as_posix()
        st = p.stat()
        known = ingested.get(rel)
        pending = known is None or st.st_mtime > known["file_mtime"] \
            or st.st_size != known["file_bytes"]
        if pending:
            behind += 1
        sources.append({
            "source": rel, "bytes": st.st_size,
            "file_age_s": round(now - st.st_mtime, 1),
            "records": known["n_records"] if known else 0,
            "bad_lines": known["n_bad_lines"] if known else 0,
            "pending": pending,
            "last_ingest": known["ingested_at"] if known else None,
        })

    cov = coverage(var_dir)
    uncollected = [c for c in cov if c["status"] == "uncollected"]

    return {
        "at": _utcnow().isoformat(),
        "heartbeat": hb,
        "db": {"exists": db_exists, "records": total_records,
               "bytes": db_path.stat().st_size if db_exists else 0,
               "sources_behind": behind},
        "sources": sources,
        "coverage": {
            "files_total": len(cov),
            "collected": sum(1 for c in cov if c["status"] == "collected"),
            "state": sum(1 for c in cov if c["status"] == "state"),
            "projection": sum(1 for c in cov if c["status"] == "projection"),
            "uncollected": uncollected,   # the list itself — must be empty to be healthy
        },
    }


def history(var_dir: Path, db_path: Path, hours: int = 48) -> Dict[str, Any]:
    """The historical half: volumes over time + pipeline state, straight from SQLite."""
    if not db_path.exists():
        return {"available": False}
    from omli.logdb.analyze import analyze
    from omli.logdb.pipeline import EmbedPipeline
    from omli.logdb.vector_store import VectorStore
    pipe = EmbedPipeline(var_dir.parent, db_path)
    with LogDB(db_path) as db:
        stats = analyze(db)
        by_hour = [dict(r) for r in db.query(
            "SELECT substr(ts, 1, 13) AS hour, COUNT(*) AS records "
            "FROM records WHERE ts IS NOT NULL "
            "GROUP BY hour ORDER BY hour DESC LIMIT ?", (hours,))][::-1]
        no_ts = db.query(
            "SELECT COUNT(*) AS n FROM records WHERE ts IS NULL")[0]["n"]
        store = VectorStore(db.conn)
        vector_db = {
            "vectors": store.count(),
            "by_embedder": store.embedders(),
            "active_embedder": pipe.config.embedder_name,
            "backlog_records": pipe.backlog(db, store),
        }

    corpus = var_dir / "logdb_corpus.jsonl"
    index = var_dir / "log_vectors.jsonl"

    def _lines(p: Path) -> int:
        if not p.exists():
            return 0
        with p.open("rb") as fh:
            return sum(1 for _ in fh)

    return {
        "available": True,
        "total_records": stats["total_records"],
        "no_ts_records": no_ts,
        "days": stats["days"],
        "gap_days": stats["gap_days"],
        "by_hour": by_hour,
        "sources": stats["sources"],
        "projects": stats["projects"][:10],
        "text": stats["text"],
        "pipeline": {"corpus_chunks": _lines(corpus), "vectors": _lines(index)},
        "vector_db": vector_db,
    }


# --------------------------------------------------------------------------- #
# per-source drill-down (the /logs page's click-to-expand)
# --------------------------------------------------------------------------- #

def _path_family(path: str) -> str:
    """Collapse parameterised segments so request paths group into families."""
    parts = []
    for seg in str(path).split("/"):
        if seg and (seg.isdigit() or len(seg) >= 16
                    or (any(c.isdigit() for c in seg) and len(seg) >= 8)):
            parts.append(":id")
        else:
            parts.append(seg)
    return "/".join(parts) or "/"


def _quantile(sorted_vals: List[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def source_detail(db_path: Path, name: str) -> Dict[str, Any]:
    """Everything the expanded source row shows: kinds, hourly volume, projects,
    latest samples — plus a request breakdown (path families, statuses) when the
    source carries runtime access rows.

    ``name`` is either an exact source or a rolled-up ``transcripts/<slug>/*``
    (the shape the history table shows for per-project transcript groups).
    """
    if name.endswith("/*"):
        where, params = "source LIKE ?", (name[:-1] + "%",)
    else:
        where, params = "source = ?", (name,)

    with LogDB(db_path) as db:
        total = db.query(
            f"SELECT COUNT(*) AS n, COUNT(DISTINCT source) AS files, "
            f"       MIN(ts) AS first_ts, MAX(ts) AS last_ts "
            f"FROM records WHERE {where}", params)[0]
        if total["n"] == 0:
            return {"found": False, "name": name}

        kinds = [dict(r) for r in db.query(
            f"SELECT COALESCE(kind, '(none)') AS kind, COUNT(*) AS records, "
            f"       CAST(AVG(n_chars) AS INTEGER) AS avg_chars "
            f"FROM records WHERE {where} GROUP BY 1 ORDER BY records DESC LIMIT 12",
            params)]
        by_hour = [dict(r) for r in db.query(
            f"SELECT substr(ts, 1, 13) AS hour, COUNT(*) AS records "
            f"FROM records WHERE {where} AND ts IS NOT NULL "
            f"GROUP BY hour ORDER BY hour DESC LIMIT 72", params)][::-1]
        projects = [dict(r) for r in db.query(
            f"SELECT COALESCE(project, '(none)') AS project, COUNT(*) AS records "
            f"FROM records WHERE {where} GROUP BY 1 ORDER BY records DESC LIMIT 8",
            params)]
        samples = [dict(r) for r in db.query(
            f"SELECT ts, kind, substr(text, 1, 160) AS preview "
            f"FROM records WHERE {where} AND n_chars > 0 "
            f"ORDER BY ts DESC LIMIT 5", params)]

        # request breakdown for runtime access rows (path/method/status live in raw)
        requests = None
        if any(k["kind"] == "request" for k in kinds):
            fams: Dict[str, List[float]] = {}
            statuses: Dict[str, int] = {}
            rows = db.query(
                f"SELECT json_extract(raw, '$.path') AS path, "
                f"       json_extract(raw, '$.status') AS status, "
                f"       json_extract(raw, '$.ms') AS ms "
                f"FROM records WHERE {where} AND kind = 'request'", params)
            for r in rows:
                fam = _path_family(r["path"] or "/")
                fams.setdefault(fam, []).append(float(r["ms"] or 0.0))
                statuses[str(r["status"])] = statuses.get(str(r["status"]), 0) + 1
            top = []
            for fam, vals in sorted(fams.items(), key=lambda kv: -len(kv[1]))[:10]:
                vals.sort()
                top.append({"path": fam, "n": len(vals),
                            "median_ms": round(_quantile(vals, 0.50), 1),
                            "p95_ms": round(_quantile(vals, 0.95), 1),
                            "total_s": round(sum(vals) / 1000, 1)})
            requests = {"total": len(rows), "paths": top,
                        "statuses": dict(sorted(statuses.items()))}

    return {
        "found": True, "name": name, "records": total["n"], "files": total["files"],
        "first_ts": total["first_ts"], "last_ts": total["last_ts"],
        "kinds": kinds, "by_hour": by_hour, "projects": projects,
        "samples": samples, "requests": requests,
    }


def heartbeat_detail(db_path: Path, name: str) -> Dict[str, Any]:
    """Third-level drill-down over one source's heartbeat rows: server sessions
    (contiguous runs per pid), coverage gaps, and the load profile the 1 Hz
    beats encode (requests_1s distribution, busiest minute, threads range).

    Reads raw beats AND ``heartbeat_rollup`` records (memory compaction rolls beats
    older than the retention window into per-minute aggregates). Sessions, gaps,
    request sums, idle% and max stay exact across both; the per-second percentiles
    (p50/p95/p99) come from raw beats only — that resolution is what the recent
    full-resolution window exists to preserve."""
    if name.endswith("/*"):
        where, params = "source LIKE ?", (name[:-1] + "%",)
    else:
        where, params = "source = ?", (name,)
    with LogDB(db_path) as db:
        raw_rows = db.query(
            f"SELECT ts, "
            f"       json_extract(raw, '$.pid') AS pid, "
            f"       json_extract(raw, '$.requests_total') AS req_total, "
            f"       json_extract(raw, '$.requests_1s') AS req_1s, "
            f"       json_extract(raw, '$.errors_total') AS err_total, "
            f"       json_extract(raw, '$.threads') AS threads "
            f"FROM records WHERE {where} AND kind = 'heartbeat' AND ts IS NOT NULL "
            f"ORDER BY ts", params)
        roll_rows = db.query(
            f"SELECT ts, raw FROM records "
            f"WHERE {where} AND kind = 'heartbeat_rollup' AND ts IS NOT NULL "
            f"ORDER BY ts", params)

    # Normalize both shapes into intervals: (pid, start, end, beats, counters).
    intervals: List[Dict[str, Any]] = []
    r1_raw: List[int] = []
    total_beats = idle_s = req_max = 0
    per_min: Dict[str, int] = {}
    for r in raw_rows:
        dt = _parse_iso(r["ts"])
        if dt is None:
            continue
        v = int(r["req_1s"] or 0)
        r1_raw.append(v)
        req_max = max(req_max, v)
        idle_s += 1 if v == 0 else 0
        total_beats += 1
        m = dt.strftime("%Y-%m-%d %H:%M")
        per_min[m] = per_min.get(m, 0) + v
        intervals.append({"pid": r["pid"], "start": dt, "end": dt,
                          "req_total": r["req_total"], "err_total": r["err_total"],
                          "thr_min": r["threads"] or 0, "thr_max": r["threads"] or 0})
    for r in roll_rows:
        try:
            agg = json.loads(r["raw"])
        except ValueError:
            continue
        start = _parse_iso(agg.get("first_ts")) or _parse_iso(r["ts"])
        if start is None:
            continue
        end = _parse_iso(agg.get("last_ts")) or start
        total_beats += int(agg.get("beats") or 0)
        idle_s += int(agg.get("idle_s") or 0)
        req_max = max(req_max, int(agg.get("req_1s_max") or 0))
        m = (agg.get("minute") or (r["ts"] or "")[:16]).replace("T", " ")
        per_min[m] = per_min.get(m, 0) + int(agg.get("req_1s_sum") or 0)
        intervals.append({"pid": agg.get("pid"), "start": start, "end": end,
                          "req_total": agg.get("req_total_last"),
                          "err_total": agg.get("err_total_last"),
                          "thr_min": agg.get("threads_min") or 0,
                          "thr_max": agg.get("threads_max") or 0})
    if not intervals:
        return {"found": False, "name": name}

    # sessions: contiguous (<=30s between intervals) runs per pid
    by_pid: Dict[Any, List[Dict[str, Any]]] = {}
    for iv in intervals:
        by_pid.setdefault(iv["pid"], []).append(iv)
    session_rows = []
    for pid, items in by_pid.items():
        items.sort(key=lambda iv: iv["start"])
        run: Optional[Dict[str, Any]] = None
        for iv in items:
            if run is not None and (iv["start"] - run["end"]).total_seconds() <= 30:
                run["end"] = max(run["end"], iv["end"])
                if iv["req_total"] is not None:
                    run["req_total"] = iv["req_total"]
                if iv["err_total"] is not None:
                    run["err_total"] = iv["err_total"]
                run["thr_min"] = min(run["thr_min"], iv["thr_min"])
                run["thr_max"] = max(run["thr_max"], iv["thr_max"])
            else:
                if run is not None:
                    session_rows.append(run)
                run = dict(iv)
        if run is not None:
            session_rows.append(run)
    session_rows = [{
        "pid": s["pid"], "start": s["start"].isoformat(), "end": s["end"].isoformat(),
        "dur_s": int((s["end"] - s["start"]).total_seconds()),
        "requests": s["req_total"], "errors": s["err_total"],
        "threads_min": s["thr_min"], "threads_max": s["thr_max"],
    } for s in sorted(session_rows, key=lambda s: s["start"])]

    # coverage gaps: >30s of silence between consecutive covered spans (any pid)
    gaps = []
    cur_end = None
    for iv in sorted(intervals, key=lambda iv: iv["start"]):
        if cur_end is not None:
            d = (iv["start"] - cur_end).total_seconds()
            if d > 30:
                gaps.append({"from": cur_end.isoformat(),
                             "to": iv["start"].isoformat(), "dur_s": int(d)})
        cur_end = iv["end"] if cur_end is None else max(cur_end, iv["end"])

    r1_raw.sort()
    per_hour: Dict[str, int] = {}
    for m, v in per_min.items():
        h = m[:13].replace(" ", "T")
        per_hour[h] = per_hour.get(h, 0) + v
    busiest = max(per_min.items(), key=lambda kv: kv[1]) if per_min else ("", 0)

    return {
        "found": True, "name": name,
        "beats": total_beats,
        "up_hours": round(sum(s["dur_s"] for s in session_rows) / 3600, 2),
        "sessions": session_rows[-20:],
        "gaps": gaps[-20:],
        "load": {"p50": _quantile(r1_raw, 0.50), "p95": _quantile(r1_raw, 0.95),
                 "p99": _quantile(r1_raw, 0.99), "max": req_max,
                 "idle_pct": round(100 * idle_s / max(1, total_beats)),
                 "busiest_minute": {"at": busiest[0], "requests": busiest[1]}},
        "req_per_hour": [{"hour": h, "requests": n}
                         for h, n in sorted(per_hour.items())][-48:],
    }


def path_detail(db_path: Path, name: str, path_fam: str) -> Dict[str, Any]:
    """Third-level drill-down for one request path family inside one source:
    hourly latency trend and the slowest individual requests, from the raw rows."""
    if name.endswith("/*"):
        where, params = "source LIKE ?", (name[:-1] + "%",)
    else:
        where, params = "source = ?", (name,)
    with LogDB(db_path) as db:
        rows = db.query(
            f"SELECT ts, json_extract(raw, '$.path') AS path, "
            f"       json_extract(raw, '$.status') AS status, "
            f"       json_extract(raw, '$.ms') AS ms "
            f"FROM records WHERE {where} AND kind = 'request'", params)
    hits = [r for r in rows if _path_family(r["path"] or "/") == path_fam]
    if not hits:
        return {"found": False, "name": name, "path": path_fam}

    hourly: Dict[str, List[float]] = {}
    statuses: Dict[str, int] = {}
    for r in hits:
        hourly.setdefault((r["ts"] or "")[:13], []).append(float(r["ms"] or 0.0))
        statuses[str(r["status"])] = statuses.get(str(r["status"]), 0) + 1
    by_hour = []
    for h, vals in sorted(hourly.items()):
        vals.sort()
        by_hour.append({"hour": h, "n": len(vals),
                        "median_ms": round(_quantile(vals, 0.50), 1),
                        "p95_ms": round(_quantile(vals, 0.95), 1)})
    slowest = sorted(hits, key=lambda r: -(float(r["ms"] or 0.0)))[:8]
    return {
        "found": True, "name": name, "path": path_fam, "n": len(hits),
        "statuses": dict(sorted(statuses.items())),
        "by_hour": by_hour[-48:],
        "slowest": [{"ts": r["ts"], "path": r["path"], "status": r["status"],
                     "ms": round(float(r["ms"] or 0.0), 1)} for r in slowest],
    }
