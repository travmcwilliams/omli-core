"""Local hardware telemetry for the floor HUD — a live, system-monitor-style feed.

Two payloads:

  * specs()         — static machine identity, collected once at import: CPU model,
                      core counts, max clock, total RAM, GPU model, OS. Cheap to serve.
  * read_hardware() — one live sample: overall + per-core CPU%, current clock, memory,
                      optional GPU (util / mem / temp), and NETWORK + DISK throughput
                      computed as deltas over wall-clock since the previous sample.

Read-only and best-effort: psutil drives CPU / RAM / net / disk; an optional nvidia-smi
probe adds the GPU gauge when a card is present. Nothing here raises — a missing probe
just omits that field so the HUD degrades gracefully on any machine.

`cpu_percent(interval=None)` is non-blocking and reports load since the previous call,
so we prime it (overall + per-cpu) once at import and let the HUD's ~1s polling supply
the comparison window — no sleeping inside the request handler.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import time
from typing import Optional

import psutil

from omli import hardware as core_hardware

# Prime the non-blocking CPU counters so the first real read isn't a meaningless 0.
psutil.cpu_percent(interval=None)
psutil.cpu_percent(interval=None, percpu=True)

# Resolve nvidia-smi once; None => no NVIDIA GPU probing on this box.
_SMI: Optional[str] = shutil.which("nvidia-smi")

# Rolling state for rate (delta/dt) metrics — network + disk counters + last clock.
_last: dict = {"net": None, "disk": None, "t": None}

# Short-TTL cache for the GPU probe. nvidia-smi is a ~1-2s subprocess spawn; without this,
# every HUD/perf poll (and every open page) re-spawns it, so rapid polling piled multi-second
# latency onto /api/hardware and /api/perf and tied up threadpool threads. One probe per
# window is plenty for a ~1s HUD, and it degrades to "no GPU field" exactly as before.
_GPU_TTL_S = 2.0
_gpu_cache: dict = {"t": None, "value": None}


# --------------------------------------------------------------------------- #
# static specs (collected once)
# --------------------------------------------------------------------------- #
def _cpu_name() -> str:
    try:
        if platform.system() == "Windows":
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception:
        pass
    return platform.processor() or platform.machine() or "CPU"


def _gpu_name() -> Optional[str]:
    if not _SMI:
        return None
    try:
        r = subprocess.run([_SMI, "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=2)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.splitlines()[0].strip()
    except Exception:
        pass
    return None


def _build_specs() -> dict:
    try:
        freq = psutil.cpu_freq()
    except Exception:
        freq = None
    vm = psutil.virtual_memory()
    out = {
        "cpu_model": _cpu_name(),
        "cores_physical": psutil.cpu_count(logical=False),
        "cores_logical": psutil.cpu_count(logical=True),
        "cpu_max_mhz": round(freq.max) if freq and freq.max else None,
        "ram_total_gb": round(vm.total / 1e9, 1),
        "os": f"{platform.system()} {platform.release()}".strip(),
        "hostname": platform.node(),
    }
    g = _gpu_name()
    if g:
        out["gpu_model"] = g
    return out


_SPECS = _build_specs()


def specs() -> dict:
    """Static machine identity for the HUD header (cached at import)."""
    return dict(_SPECS)


# --------------------------------------------------------------------------- #
# live sample
# --------------------------------------------------------------------------- #
def _gpu() -> Optional[dict]:
    """Best-effort NVIDIA GPU stats (util / mem / temp), or None if unavailable.

    Cached for ``_GPU_TTL_S`` so bursts of polls share one nvidia-smi spawn.
    """
    if not _SMI:
        return None
    now = time.monotonic()
    if _gpu_cache["t"] is not None and (now - _gpu_cache["t"]) < _GPU_TTL_S:
        return _gpu_cache["value"]
    result = _gpu_probe()
    _gpu_cache["t"], _gpu_cache["value"] = now, result
    return result


def _gpu_probe() -> Optional[dict]:
    """Uncached single GPU read in HUD shape (util / mem in GB / temp), or None.

    Delegates to the core probe (``omli.hardware``) so there is one nvidia-smi
    implementation, and reshapes to the GB-rounded form the HUD has always used.
    """
    raw = core_hardware.probe_gpu()
    if raw is None:
        return None
    return {
        "percent": raw["util_pct"],
        "used_gb": round(raw["mem_used_mb"] / 1024, 1),
        "total_gb": round(raw["mem_total_mb"] / 1024, 1),
        "temp_c": raw["temp_c"],
    }


def read_hardware() -> dict:
    """One live sample of local hardware load + throughput for the HUD."""
    now = time.monotonic()
    cpu = psutil.cpu_percent(interval=None)
    percpu = psutil.cpu_percent(interval=None, percpu=True)
    vm = psutil.virtual_memory()
    try:
        freq = psutil.cpu_freq()
    except Exception:
        freq = None

    # network + disk throughput as deltas over the real interval since last sample.
    net = psutil.net_io_counters()
    try:
        disk = psutil.disk_io_counters()
    except Exception:
        disk = None
    dt = (now - _last["t"]) if _last["t"] else None
    up_bps = down_bps = dr_bps = dw_bps = 0.0
    if dt and dt > 0:
        if _last["net"]:
            up_bps = max(0.0, (net.bytes_sent - _last["net"].bytes_sent) / dt)
            down_bps = max(0.0, (net.bytes_recv - _last["net"].bytes_recv) / dt)
        if disk and _last["disk"]:
            dr_bps = max(0.0, (disk.read_bytes - _last["disk"].read_bytes) / dt)
            dw_bps = max(0.0, (disk.write_bytes - _last["disk"].write_bytes) / dt)
    _last["net"], _last["disk"], _last["t"] = net, disk, now

    out = {
        "cpu": {
            "percent": round(cpu, 1),
            "cores": psutil.cpu_count(),
            "per_core": [round(x, 1) for x in percpu],
            "freq_mhz": round(freq.current) if freq and freq.current else None,
        },
        "mem": {
            "percent": round(vm.percent, 1),
            "used_gb": round((vm.total - vm.available) / 1e9, 1),
            "total_gb": round(vm.total / 1e9, 1),
        },
        "net": {
            "down_mbps": round(down_bps * 8 / 1e6, 2),
            "up_mbps": round(up_bps * 8 / 1e6, 2),
        },
        "disk": {
            "read_mbs": round(dr_bps / 1e6, 2),
            "write_mbs": round(dw_bps / 1e6, 2),
        },
        "procs": len(psutil.pids()),
    }
    g = _gpu()
    if g is not None:
        out["gpu"] = g
    return out
