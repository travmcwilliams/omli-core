"""OMLion — the hub's companion: one face over OMLi's real state, plus a command line.

Three jobs, all derived from signals that already exist (nothing here adds state):

  * **build_state()** — one aggregate snapshot for the page: operating status,
    recent runs, running work (WITH background: pool item titles, each inflight
    project's last beacon + roadmap focus), performance, token usage, hardware.
    Every section is best-effort; a failed probe is an empty section, never an
    error.
  * **handle_command()** — the command box. Known read queries (status, runs,
    running, pool, about <project>, perf, usage, projects, help) are answered
    deterministically from real state — no model. Anything else becomes ONE
    local-model call grounded on the live state snapshot AND on the most
    relevant snippets retrieved from OMLi's own corpus (docs, artifacts,
    CLAUDE.md/README — the same stdlib TF-IDF index the mind-map and Control-Room
    chat use), so the lion answers "how does OMLi work" as well as "what is it
    doing now". Retrieval is a deterministic pre-step (Primitive 2) and best-effort;
    a deterministic offline fallback still fires if no model is reachable.
  * **execute_action()** — the gated hands. Commands that would CHANGE anything
    (process the bridge queue, run the backlog, kill a process) are never
    executed from handle_command(); it returns a *proposal* the page renders as
    a confirm chip. Only an explicit confirm reaches execute_action(), which
    runs a small whitelist and appends to the audit log (Primitive 4). The
    process kill reuses procs.kill_process and its deny-list unchanged.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from omli.models.errors import ModelError

Generate = Callable[[str], str]

_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- state

def _project_focus(project: str) -> str:
    """One line of roadmap background: the active sprint and what's in motion."""
    try:
        from omli.viz.roadmap import load_roadmap
        rm = load_roadmap(project)
    except Exception:
        return ""
    for sprint in rm.get("sprints", []):
        if sprint.get("status") == "done":
            continue
        doing = [r.get("title", "") for r in sprint.get("requirements", [])
                 if r.get("status") == "doing"][:2]
        bits = f"sprint “{sprint.get('name', '?')}”"
        if sprint.get("goal"):
            bits += f" — {sprint['goal']}"
        if doing:
            bits += " · doing: " + "; ".join(doing)
        return bits
    return ""


def _task_background(projects: list[str]) -> dict[str, dict[str, Any]]:
    """Per inflight project: its last beacon (what it just said it was doing)
    plus its roadmap focus (what it is working toward)."""
    try:
        from omli.viz.status import _beacon_last
        beacons = _beacon_last()
    except Exception:
        beacons = {}
    out: dict[str, dict[str, Any]] = {}
    for p in projects:
        rec = beacons.get(p) or {}
        out[p] = {
            "action": rec.get("action", ""),
            "detail": rec.get("detail", ""),
            "status": rec.get("status", ""),
            "ts": rec.get("ts", ""),
            "focus": _project_focus(p),
        }
    return out


def _clean_run_text(text: str) -> str:
    """Beacon narratives can stutter ('commit: commit: …'); collapse the repeats."""
    return re.sub(r"\b(\w[\w-]*):\s+\1:\s+", r"\1: ", str(text or ""))


def build_state() -> dict[str, Any]:
    """One aggregate snapshot of the hub. Sections degrade to {} independently."""
    out: dict[str, Any] = {}
    try:
        from omli.viz.status import build_status
        out["status"] = build_status()
    except Exception:
        out["status"] = {}
    try:
        from omli.viz.status import recent_runs
        runs = recent_runs(limit=6)
        for r in runs:
            r["title"] = _clean_run_text(r.get("title", ""))
            r["narrative"] = _clean_run_text(r.get("narrative", ""))
        out["runs"] = runs
    except Exception:
        out["runs"] = []
    try:
        from omli.viz.procs import work_snapshot
        work = work_snapshot()
        pool = work.get("pool") or {}
        items = pool.get("items") or []
        executing = work.get("executing", [])
        editing = work.get("editing", [])
        out["work"] = {
            "executing": executing,
            "editing": editing,
            "tasks": _task_background(sorted(set(executing) | set(editing))),
            "requests": [{"from": r.get("from", ""), "to": r.get("to", ""),
                          "intent": r.get("intent", ""), "summary": r.get("summary", "")}
                         for r in work.get("requests", [])],
            "pool": {"count": len(items), "paused": bool(pool.get("paused")),
                     "items": [{"project": i.get("project", ""),
                                "title": i.get("title", ""),
                                "why": i.get("why", ""),
                                "tag": i.get("tag", ""),
                                "status": i.get("status", "")}
                               for i in items[:12]]},
            "orchestrator": (work.get("orchestrator") or {}),
        }
    except Exception:
        out["work"] = {}
    try:
        from omli.viz.perf import snapshot
        snap = snapshot()
        out["perf"] = {
            "host": snap.get("host", {}),
            "roles": snap.get("roles", {}),
            "subsystems": snap.get("subsystems", {}),
        }
    except Exception:
        out["perf"] = {}
    try:
        from omli.viz.usage import build_usage
        usage = build_usage()
        out["usage"] = {
            "total_in": usage.get("total_in", 0),
            "total_out": usage.get("total_out", 0),
            "est_cost": usage.get("est_cost", 0),
            "calls": usage.get("calls", len(usage.get("by_model", []) or [])),
            "by_model": usage.get("by_model", [])[:5],
        }
    except Exception:
        out["usage"] = {}
    try:
        from omli.viz.hardware import read_hardware
        hw = read_hardware()
        gpu = hw.get("gpu") or {}
        out["hardware"] = {
            "cpu_percent": (hw.get("cpu") or {}).get("percent"),
            "mem_percent": (hw.get("mem") or {}).get("percent"),
            "gpu": {"util_percent": gpu.get("percent"),
                    "used_gb": gpu.get("used_gb"), "temp_c": gpu.get("temp_c")},
        }
    except Exception:
        out["hardware"] = {}
    return out


def _fmt_tokens(n: Any) -> str:
    try:
        n = int(n)
    except Exception:
        return "0"
    if n >= 1_000_000:
        return f"{n/1e6:.1f}M"
    if n >= 1_000:
        return f"{n/1e3:.1f}k"
    return str(n)


def summarize_state(state: dict[str, Any]) -> str:
    """A compact plain-text digest — the model's grounding and the offline voice."""
    lines: list[str] = []
    st = state.get("status") or {}
    if st:
        lines.append(f"Operating state: {st.get('label', '?')} — {st.get('reason', '')}")
    work = state.get("work") or {}
    if work:
        ex, ed = work.get("executing", []), work.get("editing", [])
        if ex:
            lines.append("Executing: " + ", ".join(ex))
        if ed:
            lines.append("Being edited: " + ", ".join(ed))
        tasks = work.get("tasks") or {}
        for p, t in tasks.items():
            bg = []
            if t.get("detail"):
                bg.append(f"last activity: {t.get('action', '')} — {t['detail']}")
            if t.get("focus"):
                bg.append(f"focus: {t['focus']}")
            if bg:
                lines.append(f"  {p}: " + " | ".join(bg))
        reqs = work.get("requests", [])
        if reqs:
            lines.append("Pending bridge requests: " +
                         "; ".join(r.get("summary") or
                                   f"{r.get('from') or '?'}→{r.get('to') or '?'}"
                                   for r in reqs))
        pool = work.get("pool", {})
        if pool.get("count"):
            lines.append(f"Up-Next pool ({pool['count']} item(s)"
                         + (", paused" if pool.get("paused") else "") + "):")
            for i in pool.get("items", [])[:8]:
                why = f" — {i['why']}" if i.get("why") else ""
                lines.append(f"  - [{i.get('project', '?')}] {i.get('title', '')}{why}")
    runs = state.get("runs") or []
    if runs:
        lines.append("Recent runs:")
        lines.extend(f"  - {'✅' if r.get('ok') else '⚠️'} {r.get('narrative') or r.get('title', '')}"
                     for r in runs[:4])
    usage = state.get("usage") or {}
    if usage:
        lines.append(f"Tokens all-time: {_fmt_tokens(usage.get('total_in'))} in / "
                     f"{_fmt_tokens(usage.get('total_out'))} out, "
                     f"est cost ${float(usage.get('est_cost') or 0):.2f}")
    hw = state.get("hardware") or {}
    if hw:
        bits = []
        if hw.get("cpu_percent") is not None:
            bits.append(f"CPU {hw['cpu_percent']}%")
        if hw.get("mem_percent") is not None:
            bits.append(f"RAM {hw['mem_percent']}%")
        gpu = hw.get("gpu") or {}
        if isinstance(gpu, dict) and gpu.get("util_percent") is not None:
            bits.append(f"GPU {gpu['util_percent']}%")
        if bits:
            lines.append("Hardware: " + " · ".join(bits))
    return "\n".join(lines) or "No state available."


# --------------------------------------------------------------------------- commands

HELP = (
    "I answer these directly from real state: status · runs · running · pool · "
    "about <project> · perf · usage · projects. Actions I propose and you confirm: "
    "process bridge · run backlog [N] · kill <pid> [force]. Anything else I take to "
    "the local model, grounded on a live snapshot of the hub."
)


def _reply_status(state: dict) -> str:
    st = state.get("status") or {}
    if not st:
        return "I can't read the hub's status right now."
    return f"{st.get('label', '?')} — {st.get('reason', 'no detail')}."


def _reply_runs(state: dict) -> str:
    runs = state.get("runs") or []
    if not runs:
        return "No completed runs on record yet."
    return "Recent runs:\n" + "\n".join(
        f"• {'✅' if r.get('ok') else '⚠️'} {r.get('narrative') or r.get('title', '')}"
        for r in runs)


def _reply_running(state: dict) -> str:
    work = state.get("work") or {}
    tasks = work.get("tasks") or {}
    parts = []
    for kind, names in (("Executing", work.get("executing", [])),
                        ("Being edited", work.get("editing", []))):
        for p in names:
            t = tasks.get(p) or {}
            line = f"{kind}: {p}"
            if t.get("detail"):
                line += f"\n    last: {t.get('action', '')} — {t['detail']}"
            if t.get("focus"):
                line += f"\n    focus: {t['focus']}"
            parts.append(line)
    reqs = work.get("requests", [])
    if reqs:
        parts.append("Bridge queue:\n" + "\n".join(
            "    " + (r.get("summary") or f"{r.get('from') or '?'}→{r.get('to') or '?'}")
            for r in reqs))
    pool = work.get("pool", {})
    if pool.get("count"):
        head = f"Up-Next pool: {pool['count']} item(s)" + (" — paused" if pool.get("paused") else "")
        items = "\n".join(f"    • [{i.get('project', '?')}] {i.get('title', '')}"
                          for i in pool.get("items", [])[:5])
        more = pool["count"] - min(5, len(pool.get("items", [])))
        parts.append(head + ("\n" + items if items else "")
                     + (f"\n    … and {more} more (say `pool`)" if more > 0 else ""))
    return "\n".join(parts) or "Nothing is running right now — the floor is quiet."


def _reply_pool(state: dict) -> str:
    pool = (state.get("work") or {}).get("pool") or {}
    items = pool.get("items", [])
    if not pool.get("count"):
        return "The Up-Next pool is empty."
    lines = [f"Up-Next pool — {pool['count']} item(s)"
             + (" (paused)" if pool.get("paused") else "") + ":"]
    for i in items:
        why = f"\n    why: {i['why']}" if i.get("why") else ""
        lines.append(f"• [{i.get('project', '?')}] {i.get('title', '')}{why}")
    hidden = pool["count"] - len(items)
    if hidden > 0:
        lines.append(f"… and {hidden} more (see the Mind's Up-Next panel for the full list).")
    return "\n".join(lines)


def _reply_about(project: str, state: dict) -> str:
    """A grounded dossier for one project: registry, roadmap, last activity, queue."""
    project = project.strip().lower()
    if not project:
        return "about needs a project name — e.g. `about my-project`."
    lines = [f"{project}:"]
    try:
        from omli.ingest.registry import load_project_registry
        reg = load_project_registry(_ROOT / "packs" / "projects.yaml")
        entry = next((e for e in reg.active + reg.skipped
                      if e.name.lower() == project), None)
        if entry is not None:
            lines.append(f"• lives at {entry.path}")
    except Exception:
        pass
    focus = _project_focus(project)
    if focus:
        lines.append(f"• focus: {focus}")
    try:
        from omli.viz.roadmap import load_roadmap
        stats = load_roadmap(project).get("stats") or {}
        if stats.get("total"):
            lines.append(f"• roadmap: {stats.get('done', 0)}/{stats['total']} requirements done "
                         f"({stats.get('pct', 0)}%), {stats.get('doing', 0)} in motion, "
                         f"{stats.get('blocked', 0)} blocked")
    except Exception:
        pass
    t = ((state.get("work") or {}).get("tasks") or {}).get(project) or {}
    if t.get("detail"):
        lines.append(f"• last activity: {t.get('action', '')} — {t['detail']}")
    queued = [i for i in ((state.get("work") or {}).get("pool") or {}).get("items", [])
              if str(i.get("project", "")).lower() == project]
    if queued:
        titles = list(dict.fromkeys(i.get("title", "") for i in queued))  # de-dupe, keep order
        lines.append("• queued up next: " + "; ".join(titles[:3]))
    runs = [r for r in state.get("runs") or []
            if str(r.get("project", "")).lower() == project]
    if runs:
        lines.append(f"• last run: {'✅' if runs[0].get('ok') else '⚠️'} "
                     f"{runs[0].get('narrative') or runs[0].get('title', '')}")
    if len(lines) == 1:
        return (f"I don't have background on “{project}” — it isn't in the registry, "
                "the roadmaps, the queue, or recent activity.")
    return "\n".join(lines)


def _reply_perf(state: dict) -> str:
    perf, hw = state.get("perf") or {}, state.get("hardware") or {}
    parts = []
    if hw.get("cpu_percent") is not None:
        parts.append(f"CPU {hw['cpu_percent']}%")
    if hw.get("mem_percent") is not None:
        parts.append(f"RAM {hw['mem_percent']}%")
    gpu = hw.get("gpu") or {}
    if isinstance(gpu, dict) and gpu.get("util_percent") is not None:
        parts.append(f"GPU {gpu['util_percent']}%")
    roles = perf.get("roles") or {}
    role_bits = []
    for role, r in roles.items() if isinstance(roles, dict) else []:
        cpu = r.get("cpu_percent") if isinstance(r, dict) else None
        if cpu is not None:
            role_bits.append(f"{role} {cpu}%")
    head = "Host: " + " · ".join(parts) if parts else "Host probe unavailable."
    return head + ("\nBy role: " + " · ".join(role_bits) if role_bits else "")


def _reply_usage(state: dict) -> str:
    u = state.get("usage") or {}
    if not u:
        return "No token usage recorded yet."
    return (f"Tokens all-time: {_fmt_tokens(u.get('total_in'))} in / "
            f"{_fmt_tokens(u.get('total_out'))} out · est cost "
            f"${float(u.get('est_cost') or 0):.2f}.")


def _reply_projects(state: dict) -> str:
    try:
        from omli.viz.status import _ingested_projects
        names = _ingested_projects()
    except Exception:
        names = []
    if not names:
        return "No projects ingested yet — run `python -m omli.ingest`."
    return (f"{len(names)} ingested projects: " + ", ".join(sorted(names))
            + ". Say `about <name>` for background on one.")


def _propose(action_id: str, label: str, args: dict[str, Any],
             detail: str) -> dict[str, Any]:
    return {"reply": detail, "source": "command",
            "action": {"id": action_id, "label": label, "args": args}}


def handle_command(text: str, *, generate: Optional[Generate] = None,
                   state: Optional[dict[str, Any]] = None,
                   retrieve: Optional[Callable[..., list[dict[str, Any]]]] = None
                   ) -> dict[str, Any]:
    """Answer one command.

    Shape: {reply, source: command|model|offline, action?, sources?}. ``sources``
    rides along on the free-text model/offline path — the corpus snippets the answer
    was grounded on. ``retrieve`` is an injectable seam (defaults to the hub's TF-IDF
    index) mirroring ``generate``, so tests stay hermetic.
    """
    t = " ".join((text or "").split())
    low = t.lower()
    if not low:
        return {"reply": HELP, "source": "command"}
    state = state if state is not None else build_state()

    if low in ("help", "?", "commands"):
        return {"reply": HELP, "source": "command"}
    if low in ("status", "state", "how are you", "how are you?"):
        return {"reply": _reply_status(state), "source": "command"}
    if low in ("runs", "recent runs", "last runs"):
        return {"reply": _reply_runs(state), "source": "command"}
    if low in ("running", "work", "procs", "processes", "what's running",
               "whats running", "what is running"):
        return {"reply": _reply_running(state), "source": "command"}
    if low in ("pool", "queue", "up next", "upnext", "backlog items"):
        return {"reply": _reply_pool(state), "source": "command"}
    for prefix in ("about ", "tell me about ", "what is ", "background on "):
        if low.startswith(prefix):
            name = t[len(prefix):].strip().rstrip("?")
            reply = _reply_about(name, state)
            if "I don't have background" not in reply:
                return {"reply": reply, "source": "command"}
            break  # unknown name → fall through to the model with the state digest
    if low in ("perf", "performance", "load"):
        return {"reply": _reply_perf(state), "source": "command"}
    if low in ("usage", "tokens", "cost"):
        return {"reply": _reply_usage(state), "source": "command"}
    if low in ("projects", "list projects"):
        return {"reply": _reply_projects(state), "source": "command"}

    # ---- gated actions: proposed here, executed only via execute_action ------
    if low in ("process bridge", "bridge", "run bridge"):
        n = len((state.get("work") or {}).get("requests", []))
        return _propose("bridge_process", "Process the bridge queue", {},
                        f"The bridge queue has {n} pending request(s). "
                        "Confirm and I'll process them through the gated chain.")
    if low.startswith("run backlog") or low == "backlog":
        words = low.split()
        limit = next((int(w) for w in words if w.isdigit()), None)
        return _propose("backlog_run", "Run the backlog assessor",
                        {"limit": limit},
                        "I'll start the backlog processor (real Agent chain over the "
                        f"ingested projects{f', limit {limit}' if limit else ''}) "
                        "in the background. Confirm to launch.")
    if low == "kill" or low.startswith("kill "):
        words = low.split()
        pid = next((int(w) for w in words if w.isdigit()), None)
        if pid is None:
            return {"reply": "kill needs a pid — e.g. `kill 12345` (add `force` to escalate).",
                    "source": "command"}
        force = "force" in words
        return _propose("kill_pid", f"Terminate pid {pid}",
                        {"pid": pid, "force": force},
                        f"Terminate process {pid}{' (forced)' if force else ''}? "
                        "The deny-list still protects this server and system processes. "
                        "Confirm to proceed.")

    # ---- everything else: retrieve corpus knowledge, then one grounded call ---
    # The deterministic reads above answer "what is the hub doing right now"; a
    # first-class assistant also answers "how does OMLi work" — so ground the model
    # on BOTH the live-state digest and the most relevant snippets from OMLi's own
    # corpus. Retrieval is best-effort: a failed probe just drops the knowledge
    # block, it never errors the turn.
    digest = summarize_state(state)
    if retrieve is None:
        try:
            from omli.mindmap.retrieve import retrieve as retrieve
        except Exception:
            retrieve = None
    snippets: list[dict[str, Any]] = []
    if retrieve is not None:
        try:
            snippets = list(retrieve(t, k=5)) or []
        except Exception:
            snippets = []
    knowledge = ""
    if snippets:
        knowledge = (
            "RELEVANT OMLi KNOWLEDGE (retrieved from the hub's own docs, artifacts, "
            "and code — lean on it and name the source when you use it):\n"
            + "\n".join(f"- [{s.get('title', '')}] {s.get('snippet', '')}"
                        for s in snippets)
            + "\n\n"
        )

    if generate is None:
        try:
            from omli.mindmap.expand import _default_generate
            generate = _default_generate()
        except Exception:
            generate = None
    if generate is not None:
        prompt = (
            "You are OMLion, the companion of OMLi — a local-first AI platform hub. "
            "You watch the hub and answer the human plainly, in at most 4 sentences, "
            "grounded ONLY in the live state and the retrieved knowledge below. If "
            "neither answers the question, say so briefly rather than inventing detail.\n\n"
            f"LIVE HUB STATE:\n{digest}\n\n"
            f"{knowledge}"
            f"HUMAN:\n{t}\n\nOMLION:"
        )
        try:
            reply = " ".join(str(generate(prompt)).split()).strip()
            if reply:
                return {"reply": reply[:1200], "source": "model", "sources": snippets}
        except ModelError:
            pass
        except Exception:
            pass
    if snippets:
        top = snippets[0]
        offline = (f"No model reachable. Closest match in OMLi's corpus — "
                   f"“{top.get('title', '')}”: {top.get('snippet', '')}\n\n"
                   f"Live state:\n{digest}")
    else:
        offline = "No model reachable, so here's the state itself:\n" + digest
    return {"reply": offline, "source": "offline", "sources": snippets}


# --------------------------------------------------------------------------- actions

def execute_action(action_id: str, args: Optional[dict[str, Any]] = None,
                   *, actor: str = "") -> dict[str, Any]:
    """Run one confirmed action from the whitelist. Returns {ok, detail}."""
    args = args or {}
    try:
        from omli.viz.procs import audit
    except Exception:
        def audit(*_a, **_k):
            return {}

    if action_id == "bridge_process":
        try:
            from omli.bridge.dispatch import process_pending
            outs = process_pending()
        except Exception as exc:
            return {"ok": False, "detail": f"bridge processing failed: {exc}"}
        audit("omlion_bridge_process", f"processed {len(outs)} request(s)", actor=actor)
        return {"ok": True, "detail": f"Processed {len(outs)} pending request(s)."}

    if action_id == "backlog_run":
        cmd = [sys.executable, "-m", "omli.backlog", "--mind"]
        limit = args.get("limit")
        if limit:
            cmd += ["--limit", str(int(limit))]
        try:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            proc = subprocess.Popen(cmd, cwd=str(_ROOT), creationflags=flags,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            return {"ok": False, "detail": f"could not launch backlog: {exc}"}
        audit("omlion_backlog_run", f"launched pid {proc.pid} ({' '.join(cmd[2:])})",
              actor=actor)
        return {"ok": True,
                "detail": f"Backlog processor launched in the background (pid {proc.pid}). "
                          "Its runs will show up in the transcript as they land."}

    if action_id == "kill_pid":
        try:
            from omli.viz.procs import kill_process
        except Exception as exc:
            return {"ok": False, "detail": f"process control unavailable: {exc}"}
        result = kill_process(int(args.get("pid", 0)), force=bool(args.get("force")))
        detail = (f"Terminated {result.get('name')} (pid {result['pid']})."
                  if result.get("ok")
                  else f"Refused/failed for pid {result.get('pid')}: {result.get('error')}")
        audit("omlion_kill", detail, status="done" if result.get("ok") else "error",
              actor=actor)
        return {"ok": bool(result.get("ok")), "detail": detail}

    return {"ok": False, "detail": f"unknown action: {action_id!r}"}
