"""Analysis — summary statistics over the log database, for humans and for JSON.

Answers the operational questions the raw JSONL files can't: what sources exist, how many
records each holds, what time span they cover, where the gaps are (records with no
timestamp, days with no logging at all), and what the embedding corpus will look like
(text coverage and length distribution) before any vectors are built.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List

from omli.logdb.db import LogDB


def _table(db: LogDB, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    return [dict(r) for r in db.query(sql, params)]


def analyze(db: LogDB) -> Dict[str, Any]:
    """The full stats bundle (JSON-serializable)."""
    total = db.count()
    # Transcript files (one per session, hundreds of them) roll up to one line per
    # project dir — 'transcripts/<slug>/*' — so the table stays readable at fleet scale.
    by_source = _table(db, """
        SELECT CASE WHEN source LIKE 'transcripts/%'
                    THEN 'transcripts/' || substr(substr(source, 13), 1,
                         instr(substr(source, 13), '/') - 1) || '/*'
                    ELSE source END AS source,
               COUNT(*) AS records, COUNT(DISTINCT source) AS n_files,
               MIN(ts) AS first_ts, MAX(ts) AS last_ts,
               SUM(CASE WHEN ts IS NULL THEN 1 ELSE 0 END) AS no_ts,
               SUM(CASE WHEN n_chars > 0 THEN 1 ELSE 0 END) AS with_text,
               CAST(AVG(n_chars) AS INTEGER) AS avg_chars, MAX(n_chars) AS max_chars
        FROM records GROUP BY 1 ORDER BY records DESC""")
    by_project = _table(db, """
        SELECT COALESCE(project, '(none)') AS project, COUNT(*) AS records
        FROM records GROUP BY project ORDER BY records DESC""")
    by_kind = _table(db, """
        SELECT source, COALESCE(kind, '(none)') AS kind, COUNT(*) AS records
        FROM records GROUP BY source, kind ORDER BY records DESC LIMIT 40""")
    by_day = _table(db, """
        SELECT substr(ts, 1, 10) AS day, COUNT(*) AS records
        FROM records WHERE ts IS NOT NULL GROUP BY day ORDER BY day""")

    days = [r["day"] for r in by_day]
    gaps: List[str] = []
    if len(days) >= 2:
        d = date.fromisoformat(days[0])
        last = date.fromisoformat(days[-1])
        have = set(days)
        while d <= last:
            if d.isoformat() not in have:
                gaps.append(d.isoformat())
            d += timedelta(days=1)

    text_rows = db.query(
        "SELECT n_chars FROM records WHERE n_chars > 0 ORDER BY n_chars")
    lengths = [r["n_chars"] for r in text_rows]

    def pct(p: float) -> int:
        return lengths[min(len(lengths) - 1, int(p * len(lengths)))] if lengths else 0

    return {
        "total_records": total,
        "sources": by_source,
        "projects": by_project,
        "kinds": by_kind,
        "days": by_day,
        "gap_days": gaps,
        "text": {
            "records_with_text": len(lengths),
            "coverage": round(len(lengths) / total, 3) if total else 0.0,
            "chars_p50": pct(0.50), "chars_p90": pct(0.90), "chars_max": pct(1.0),
        },
    }


def render(stats: Dict[str, Any]) -> str:
    """Human-readable report."""
    out: List[str] = []
    out.append(f"log database: {stats['total_records']} records, "
               f"{len(stats['sources'])} sources")
    out.append("")
    out.append(f"{'source':<28}{'records':>8}  {'first':<11}{'last':<11}"
               f"{'no-ts':>6}{'text':>6}{'avg':>6}")
    for s in stats["sources"]:
        out.append(f"{s['source']:<28}{s['records']:>8}  "
                   f"{(s['first_ts'] or '-')[:10]:<11}{(s['last_ts'] or '-')[:10]:<11}"
                   f"{s['no_ts']:>6}{s['with_text']:>6}{s['avg_chars'] or 0:>6}")
    out.append("")
    top = ", ".join(f"{p['project']}({p['records']})" for p in stats["projects"][:8])
    out.append(f"projects: {top}")
    t = stats["text"]
    out.append(f"text: {t['records_with_text']} records "
               f"({t['coverage']:.0%} coverage), "
               f"chars p50={t['chars_p50']} p90={t['chars_p90']} max={t['chars_max']}")
    if stats["days"]:
        out.append(f"active days: {len(stats['days'])} "
                   f"({stats['days'][0]['day']} .. {stats['days'][-1]['day']}), "
                   f"gap days: {len(stats['gap_days'])}")
        if stats["gap_days"]:
            out.append(f"  gaps: {', '.join(stats['gap_days'][:10])}"
                       + (" ..." if len(stats["gap_days"]) > 10 else ""))
    return "\n".join(out)
