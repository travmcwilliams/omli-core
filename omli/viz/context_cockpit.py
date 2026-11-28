"""Context Cockpit — a read-only dashboard payload for /context.

Answers one question for the human at the board: *how is context being managed
here — historically and right now?* There are three distinct things this repo
calls "context", and this module surfaces all three as one payload. It reads only
append-only ledgers and prose already on disk; it makes no model call, writes
nothing, and drives no run (it is part of the viz observation layer, Primitive-safe).

  * sync   — the hub's OUTBOUND project-context distribution (omli.context.eval):
             per-project freshness / drift / token-budget / health, plus the
             historical scorecard trend from var/context_eval.jsonl.
  * tokens — how the model's context window / token budget is spent
             (omli.viz.usage over var/token_usage.jsonl): totals + daily/weekly trend.
  * operating_model — how THIS repo's own Claude-Code session context is structured
             (CLAUDE.md layers + DEV_PROGRESS + .claude/). Populated by the Panel-B
             pass; a map of prose, by policy no metrics ledger exists for it.

Generic by construction (Primitive 1): no project names or domain strings live
here — every concrete name comes from the ledgers this module reads.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- #
# Panel A — outbound project-context sync (current + history).
# --------------------------------------------------------------------------- #
def _sync_history(scorecard_log: Path, limit: int = 40) -> List[Dict[str, Any]]:
    """The scorecard trend: one point per past `write_scorecard` run (append-only)."""
    if not scorecard_log.exists():
        return []
    points: List[Dict[str, Any]] = []
    for ln in scorecard_log.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        su = rec.get("summary", {}) or {}
        points.append({
            "at": rec.get("at"),
            "mean_health": su.get("mean_health"),
            "projects": su.get("projects"),
            "synced": su.get("synced"),
            "with_overlay": su.get("with_overlay"),
            "integrity_ok": su.get("integrity_ok"),
            "passing": su.get("passing"),
            "pass_threshold": su.get("pass_threshold"),
        })
    return points[-limit:]


def build_sync() -> Dict[str, Any]:
    """Current per-project sync health (live eval) + the historical scorecard trend.

    Resilient: any failure degrades to an empty-but-shaped panel rather than raising,
    so the cockpit still renders the other panels.
    """
    panel: Dict[str, Any] = {
        "available": False,
        "current": [],
        "summary": {},
        "history": [],
        "error": None,
    }
    try:
        from omli.context.composer import hub_root
        from omli.context.eval import (
            SCORECARD_LOG,
            evaluate_all,
            load_rubric,
            portfolio_summary,
            scores_to_json,
        )

        hub = hub_root()
        rubric = load_rubric(hub)
        scores = evaluate_all(hub, rubric)
        panel["current"] = scores_to_json(scores)
        panel["summary"] = portfolio_summary(scores, rubric)
        panel["history"] = _sync_history(hub / SCORECARD_LOG)
        panel["available"] = True
    except Exception as exc:  # pragma: no cover - defensive: never break the cockpit
        panel["error"] = f"{type(exc).__name__}: {exc}"
    return panel


# --------------------------------------------------------------------------- #
# Panel C — token / context-window budget (current + trend).
# --------------------------------------------------------------------------- #
def build_tokens() -> Dict[str, Any]:
    """The gas-pump: token totals, by-model/-project, and daily/weekly trend."""
    panel: Dict[str, Any] = {"available": False, "error": None}
    try:
        from omli.viz.usage import build_usage

        usage = build_usage()
        panel.update(usage)
        panel["available"] = True
    except Exception as exc:  # pragma: no cover - defensive
        panel["error"] = f"{type(exc).__name__}: {exc}"
    return panel


# --------------------------------------------------------------------------- #
# The cockpit payload.
# --------------------------------------------------------------------------- #
def build_cockpit(operating_model: bool = True) -> Dict[str, Any]:
    """Assemble the three-panel context dashboard payload.

    `operating_model=False` skips Panel B (used before the Panel-B pass lands, and
    in tests that don't want the filesystem scan).
    """
    payload: Dict[str, Any] = {
        "sync": build_sync(),
        "tokens": build_tokens(),
    }
    if operating_model:
        payload["operating_model"] = build_operating_model()
    return payload


# --------------------------------------------------------------------------- #
# Panel B — the Claude-Code operating model (structural map + change timeline).
#
# By Layer-B policy this has no metrics ledger: it is git-committed prose, not
# artifact data. So the "map" is the structure itself — which prose layers exist,
# how big each is (the token rent it pays every session), and how they've changed
# over time (git history). Roles are read from each file's OWN first heading, so
# no descriptions are hardcoded here (stays generic — Primitive 1).
# --------------------------------------------------------------------------- #

# Structural layers of this repo's session context, outermost → innermost. Labels
# are structural (not domain), paths are where each layer lives. Missing files are
# simply skipped, so this degrades cleanly across repos.
_LAYER_FILES = (
    ("platform", _REPO.parent / "CLAUDE.md"),        # the whole-platform guardrails
    ("repo law", _REPO / "CLAUDE.md"),               # this repo's operating principles
    ("synced context", _REPO / ".aimli" / "context.md"),
    ("plan of record", _REPO / "DEV_PROGRESS.md"),
    ("background", _REPO / "README.md"),
    ("historical", _REPO / "HANDOFF.md"),
)


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(_REPO)).replace("\\", "/")
    except ValueError:
        return ("../" + path.name) if path.name else str(path)


def _first_heading(text: str) -> str:
    """A file's self-described role: its first markdown H1, else its first prose line."""
    first_line = ""
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if not first_line:
            first_line = s.lstrip("#> ").strip()
        if s.startswith("# "):
            return s[2:].strip()[:120]
    return first_line[:120]


def _layer(kind: str, path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return None
    try:
        from omli.context.eval import estimate_tokens
        text = path.read_text(encoding="utf-8", errors="replace")
        return {
            "layer": kind,
            "file": _rel(path),
            "tokens": estimate_tokens(text),
            "role": _first_heading(text) or "(no heading)",
        }
    except Exception:  # pragma: no cover - defensive per-file
        return None


def _glob_layers(kind: str, pattern: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted(_REPO.glob(pattern)):
        row = _layer(kind, p)
        if row:
            out.append(row)
    return out


def _operating_model_timeline(limit: int = 12) -> List[Dict[str, Any]]:
    """Git history of the operating-model prose — how it's been managed over time."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(_REPO), "log", f"-n{limit}", "--date=short",
             "--format=%ad%x1f%s", "--",
             "CLAUDE.md", "DEV_PROGRESS.md", "omli/*/CLAUDE.md", ".claude"],
            capture_output=True, text=True, timeout=8,
        )
        if proc.returncode != 0:
            return []
        rows: List[Dict[str, Any]] = []
        for ln in proc.stdout.splitlines():
            if "\x1f" not in ln:
                continue
            date, subject = ln.split("\x1f", 1)
            rows.append({"date": date.strip(), "subject": subject.strip()})
        return rows
    except Exception:  # pragma: no cover - git may be absent
        return []


def build_operating_model() -> Dict[str, Any]:
    """The Claude-Code operating model as a structural map + git change timeline."""
    panel: Dict[str, Any] = {
        "available": False, "layers": [], "timeline": [], "error": None,
    }
    try:
        layers: List[Dict[str, Any]] = []
        for kind, path in _LAYER_FILES:
            row = _layer(kind, path)
            if row:
                layers.append(row)
        layers += _glob_layers("nested rule", "omli/*/CLAUDE.md")
        layers += _glob_layers("skill", ".claude/skills/*/SKILL.md")
        layers += _glob_layers("agent", ".claude/agents/*.md")
        panel["layers"] = layers
        panel["timeline"] = _operating_model_timeline()
        panel["total_tokens"] = sum(l["tokens"] for l in layers)
        panel["available"] = bool(layers)
    except Exception as exc:  # pragma: no cover - defensive
        panel["error"] = f"{type(exc).__name__}: {exc}"
    return panel
