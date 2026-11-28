"""SSH access monitor — who is connected, what their sessions run, and login history.

Three read-only layers, all readable without elevation:

  * events()        — recent auth/session events from the OS event log (Windows:
                      the OpenSSH/Operational channel via a wevtutil spawn).
  * connections     — live TCP sockets owned by the SSH daemon (listener + peers),
                      via psutil, plus per-NIC throughput deltas for the interfaces
                      the live connections actually ride on.
  * sessions        — the process tree hanging off each SSH session leader: every
                      command a remote session is running right now, command lines
                      included.

Modeled on hardware.py: read-only and best-effort — nothing here raises; a failed
probe omits its section so the page degrades gracefully on any machine. The event-log
read is a subprocess spawn, so it sits behind a short TTL cache: one spawn per window
no matter how many open pages poll (same rationale as hardware.py's GPU cache).
"""

from __future__ import annotations

import platform
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import Optional

import psutil

# The SSH daemon's process name — an OS service identity, like nvidia-smi in
# hardware.py, not domain logic.
_DAEMON_NAMES = {"sshd", "sshd.exe"}

_EVENT_LOG = "OpenSSH/Operational"
_EVENTS_TTL_S = 3.0
_events_cache: dict = {"t": None, "value": None}

# Rolling per-NIC counters so up/down rates are deltas over the real poll interval.
_last_net: dict = {"t": None, "pernic": {}}

# Deterministic event classification for the feed's color coding — substring match
# on the sshd log line, most-specific first.
_KINDS = (
    ("accepted", "accepted "),
    ("failed", "failed "),
    ("invalid", "invalid user"),
    ("closed", "connection closed"),
    ("closed", "disconnected"),
    ("closed", "connection reset"),
)


def _classify(message: str) -> str:
    low = (message or "").lower()
    for kind, needle in _KINDS:
        if needle in low:
            return kind
    return "info"


# --------------------------------------------------------------------------- #
# layer 1 — auth/session events (event log)
# --------------------------------------------------------------------------- #
def _parse_events_xml(text: str) -> list:
    """Parse `wevtutil qe ... /f:xml` output (a root-less sequence of <Event>s)."""
    if not (text or "").strip():
        return []
    try:
        root = ET.fromstring(f"<Events>{text}</Events>")
    except ET.ParseError:
        return []
    out = []
    for ev in root:
        tc = ev.find(".//{*}TimeCreated")
        when = (tc.get("SystemTime") or "") if tc is not None else ""
        datas = ev.findall(".//{*}Data")
        payload = [d.text.strip() for d in datas
                   if d.text and d.text.strip() and d.get("Name") == "payload"]
        if not payload:  # older schema: no Name attrs — take every Data element
            payload = [d.text.strip() for d in datas if d.text and d.text.strip()]
        msg = " ".join(payload)
        if msg:
            out.append({"time": when, "message": msg, "kind": _classify(msg)})
    return out


def _events_probe(limit: int = 80) -> Optional[list]:
    """Uncached event-log read, newest first, or None when unavailable."""
    if platform.system() != "Windows":
        return None
    try:
        r = subprocess.run(
            ["wevtutil", "qe", _EVENT_LOG, f"/c:{limit}", "/rd:true", "/f:xml"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode != 0:
            return None
        return _parse_events_xml(r.stdout)
    except Exception:
        return None


def events() -> Optional[list]:
    """Recent auth/session events, cached for ``_EVENTS_TTL_S``."""
    now = time.monotonic()
    if _events_cache["t"] is not None and (now - _events_cache["t"]) < _EVENTS_TTL_S:
        return _events_cache["value"]
    value = _events_probe()
    _events_cache["t"], _events_cache["value"] = now, value
    return value


# --------------------------------------------------------------------------- #
# layer 2 — live connections + throughput
# --------------------------------------------------------------------------- #
def _connections(daemon_pids: set) -> Optional[list]:
    """TCP sockets owned by the SSH daemon: the listener plus every live peer."""
    try:
        conns = psutil.net_connections(kind="tcp")
    except Exception:
        return None
    out = []
    for c in conns:
        if c.pid not in daemon_pids:
            continue
        out.append({
            "state": c.status,
            "local": c.laddr.ip if c.laddr else "",
            "lport": c.laddr.port if c.laddr else None,
            "remote": c.raddr.ip if c.raddr else "",
            "rport": c.raddr.port if c.raddr else None,
            "pid": c.pid,
        })
    out.sort(key=lambda r: (r["state"] == "LISTEN", r["remote"]))
    return out


def _throughput(conn_local_ips: set) -> list:
    """Per-NIC up/down rate deltas, restricted to the interfaces whose addresses
    carry a live SSH connection (per-connection byte counts need elevation;
    interface-level deltas do not)."""
    try:
        addrs = psutil.net_if_addrs()
        pernic = psutil.net_io_counters(pernic=True)
    except Exception:
        return []
    nics = sorted(nic for nic, alist in addrs.items()
                  if any(a.address in conn_local_ips for a in alist))
    now = time.monotonic()
    dt = (now - _last_net["t"]) if _last_net["t"] else None
    out = []
    for nic in nics:
        ctr = pernic.get(nic)
        if ctr is None:
            continue
        prev = _last_net["pernic"].get(nic)
        up_bps = down_bps = 0.0
        if prev is not None and dt and dt > 0:
            up_bps = max(0.0, (ctr.bytes_sent - prev.bytes_sent) / dt)
            down_bps = max(0.0, (ctr.bytes_recv - prev.bytes_recv) / dt)
        out.append({
            "nic": nic,
            "up_mbps": round(up_bps * 8 / 1e6, 3),
            "down_mbps": round(down_bps * 8 / 1e6, 3),
            "rx_gb": round(ctr.bytes_recv / 1e9, 2),
            "tx_gb": round(ctr.bytes_sent / 1e9, 2),
        })
    _last_net["t"], _last_net["pernic"] = now, dict(pernic)
    return out


# --------------------------------------------------------------------------- #
# layer 3 — session process trees
# --------------------------------------------------------------------------- #
def _snapshot() -> list:
    """One pass over the process table; per-process failures are skipped."""
    rows = []
    for p in psutil.process_iter(
            ["pid", "ppid", "name", "cmdline", "create_time", "username", "memory_info"]):
        try:
            info = p.info
            mem = info.get("memory_info")
            rows.append({
                "pid": info["pid"],
                "ppid": info.get("ppid"),
                "name": info.get("name") or "",
                "cmdline": " ".join(info.get("cmdline") or []),
                "started": info.get("create_time"),
                "user": info.get("username") or "",
                "rss_mb": round(mem.rss / 1e6, 1) if mem else None,
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return rows


def _is_daemon(row: dict) -> bool:
    return (row.get("name") or "").lower() in _DAEMON_NAMES


def _build_sessions(snapshot: list, remote_by_pid: Optional[dict] = None,
                    max_procs: int = 40) -> list:
    """Pure: group the process tree hanging off each SSH session leader.

    A leader is the deepest per-connection daemon (a daemon whose parent is also
    a daemon and that forks no further daemons — Windows OpenSSH runs service →
    handler → session, so intermediate daemons are not sessions); when the
    platform runs a single flat daemon, any daemon with non-daemon children
    counts instead.
    """
    remote_by_pid = remote_by_pid or {}
    by_pid = {r["pid"]: r for r in snapshot}
    kids: dict = {}
    for r in snapshot:
        kids.setdefault(r.get("ppid"), []).append(r["pid"])
    daemons = [r for r in snapshot if _is_daemon(r)]
    daemon_pids = {r["pid"] for r in daemons}

    def _has_daemon_kid(pid):
        return any(k in by_pid and _is_daemon(by_pid[k]) for k in kids.get(pid, []))

    leaders = [r for r in daemons
               if r.get("ppid") in daemon_pids and not _has_daemon_kid(r["pid"])]
    if not leaders:
        leaders = [r for r in daemons if kids.get(r["pid"])]

    sessions = []
    for leader in leaders:
        procs: list = []
        queue, seen = [leader["pid"]], set()
        while queue:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            for child_pid in kids.get(pid, []):
                child = by_pid.get(child_pid)
                if child is None or _is_daemon(child):
                    continue
                procs.append(child)
                queue.append(child_pid)
        procs.sort(key=lambda p: p.get("started") or 0)
        sessions.append({
            "pid": leader["pid"],
            "user": leader.get("user") or "",
            "started": leader.get("started"),
            "remote": remote_by_pid.get(leader["pid"], ""),
            "procs": [{k: p.get(k) for k in ("pid", "name", "cmdline", "started", "rss_mb")}
                      for p in procs[:max_procs]],
            "proc_total": len(procs),
        })
    sessions.sort(key=lambda s: s.get("started") or 0)
    return sessions


# --------------------------------------------------------------------------- #
# assembled sample
# --------------------------------------------------------------------------- #
def read_sshmon() -> dict:
    """One live sample for the SSH monitor page. Never raises; a failed probe
    omits its section."""
    out: dict = {"time": time.time()}
    try:
        snapshot = _snapshot()
    except Exception:
        snapshot = []
    daemon_pids = {r["pid"] for r in snapshot if _is_daemon(r)}
    out["daemon_running"] = bool(daemon_pids)

    remote_by_pid: dict = {}
    conns = _connections(daemon_pids) if daemon_pids else []
    if conns is not None:
        out["connections"] = conns
        est = [c for c in conns if c["state"] == "ESTABLISHED"]
        remote_by_pid = {c["pid"]: f"{c['remote']}:{c['rport']}"
                         for c in est if c.get("pid")}
        out["throughput"] = _throughput({c["local"] for c in est if c["local"]})

    try:
        sessions = _build_sessions(snapshot, remote_by_pid)
        # On Windows the service daemon owns every socket, so pid matching finds
        # no remote. When the counts line up 1:1, pair peers to sessions by
        # connection order vs. session start order (exact for the 1-session case).
        est = [c for c in (conns or []) if c["state"] == "ESTABLISHED"]
        if est and len(est) == len(sessions) and all(not s["remote"] for s in sessions):
            for c, s in zip(est, sessions):
                s["remote"] = f"{c['remote']}:{c['rport']}"
        out["sessions"] = sessions
    except Exception:
        pass

    ev = events()
    if ev is not None:
        out["events"] = ev
    return out
