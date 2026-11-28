"""Raise the OS window that hosts a running process — the sessions board's "focus".

The sessions board knows a live Claude session only by its pid. Turning that into a
window to raise takes two hops, both deterministic (no title guessing):

  * pid -> hosting shell. The Claude process itself owns no window; its parent is the
    shell (``cmd``/``powershell``) the terminal started. Walk the ancestry nearest-first
    and stop at the first ancestor that owns a usable window.
  * shell -> terminal window. Under a pseudoconsole host (Windows Terminal) the shell
    owns a 0x0 ``PseudoConsoleWindow`` whose ``GW_OWNER`` **is** the hosting terminal's
    top-level window — an exact link from a console client back to its window. On a
    classic console the shell owns a real ``ConsoleWindowClass`` window directly.

Raising it then has to defeat Windows' foreground lock: a background process (this
server) may not call ``SetForegroundWindow``. Attaching our input queue to the current
foreground thread for the duration of the call is the standard way through, with
``SwitchToThisWindow`` as the last resort.

Two honest limits, both reported back to the caller rather than hidden:

  * **tabs are not addressable.** Windows Terminal hosts many tabs in one window and
    exposes no API to select one, so sessions sharing a window resolve to the same
    handle — ``shared_with`` says so and the UI warns instead of pretending.
  * **macOS is app-level only** (activate Terminal.app); Linux is unsupported.

This is Layer-B tooling (how the work is being made), not an OMLi artifact: it observes
and raises OS windows, never touches the artifact chain, and mutates nothing on disk.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

try:                                    # process ancestry only — degrade if unavailable
    import psutil
except Exception:                       # pragma: no cover - psutil is a real dependency
    psutil = None                       # type: ignore

# How far up the process tree to look for a window-owning ancestor. A terminal sits one
# or two hops above the Claude process (claude -> shell -> host); the cap keeps a walk
# from wandering out to the session manager on a pathological tree.
_MAX_ANCESTRY = 5

# The 0x0 stand-in window a ConPTY client owns; its GW_OWNER is the real terminal window.
_PSEUDO_CLASS = "PseudoConsoleWindow"
# Window classes that are themselves a terminal window worth raising.
_TERMINAL_CLASSES = {
    "ConsoleWindowClass",               # classic conhost console
    "CASCADIA_HOSTING_WINDOW_CLASS",    # Windows Terminal
}

_GW_OWNER = 4
_GA_ROOT = 2
_SW_MINIMIZE = 6
_SW_RESTORE = 9

# The foreground *lock*: Windows refuses SetForegroundWindow from a process that has no
# foreground right (a long-running server has none — a freshly spawned one often does,
# which is why this is easy to "verify" and still fail in production). Dropping the lock
# timeout to 0 for the duration of the call is what makes the raise stick.
_SPI_GETFOREGROUNDLOCKTIMEOUT = 0x2000
_SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001
_SPIF_SENDCHANGE = 2


def is_supported() -> bool:
    """True where a focus attempt can do anything at all."""
    return sys.platform in ("win32", "darwin")


# --------------------------------------------------------------------------- #
# win32 plumbing
# --------------------------------------------------------------------------- #
def _win32() -> Tuple[Any, Any, Any]:
    """(user32, kernel32, EnumWindowsProc) with the signatures we rely on declared.

    Bound lazily and per call: importing this module must stay free on non-Windows,
    and the handles are cheap (ctypes caches the loaded library).
    """
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    # HWNDs are pointer-sized: without restype/argtypes ctypes truncates them to int32.
    user32.EnumWindows.argtypes = [proc, wintypes.LPARAM]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT,
                                             ctypes.c_void_p, wintypes.UINT]
    return user32, kernel32, proc


def _class_of(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _title_of(user32: Any, hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _windows_by_pid(user32: Any, proc: Any) -> Dict[int, List[int]]:
    """One enumeration of every top-level window, grouped by owning process."""
    from ctypes import wintypes

    out: Dict[int, List[int]] = {}

    def cb(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        out.setdefault(int(pid.value), []).append(int(hwnd))
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def _ancestry(pid: int) -> List[int]:
    """[pid, parent, grandparent, ...] nearest-first, capped."""
    chain = [int(pid)]
    if psutil is None:
        return chain
    try:
        for parent in psutil.Process(int(pid)).parents()[: _MAX_ANCESTRY]:
            chain.append(parent.pid)
    except Exception:
        pass
    return chain


def _terminal_window(user32: Any, index: Dict[int, List[int]], pid: int) -> Optional[int]:
    """The terminal window hosting `pid`, or None when nothing owns one."""
    for owner_pid in _ancestry(pid):
        for hwnd in index.get(owner_pid, []):
            cls = _class_of(user32, hwnd)
            if cls == _PSEUDO_CLASS:
                # The ConPTY stand-in: its owner is the window actually on screen.
                host = user32.GetWindow(hwnd, _GW_OWNER)
                if host:
                    return int(host)
                continue                # orphaned stand-in (host window already gone)
            if cls in _TERMINAL_CLASSES and user32.IsWindowVisible(hwnd):
                return int(user32.GetAncestor(hwnd, _GA_ROOT) or hwnd)
    return None


def _is_foreground(user32: Any, hwnd: int) -> bool:
    return int(user32.GetForegroundWindow() or 0) == int(hwnd)


def _attached_raise(user32: Any, kernel32: Any, hwnd: int) -> None:
    """SetForegroundWindow with the current foreground thread's input queue borrowed.

    Sharing an input queue makes us "the foreground process" as far as the check is
    concerned; without it a background caller is silently ignored.
    """
    fg = user32.GetForegroundWindow()
    ours = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = bool(theirs and theirs != ours
                    and user32.AttachThreadInput(ours, theirs, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(ours, theirs, False)


def _force_foreground(user32: Any, kernel32: Any, hwnd: int) -> bool:
    """Raise `hwnd` past the foreground lock. Best-effort, never raises.

    Three escalating attempts, each verified against GetForegroundWindow rather than
    against its own return value (SetForegroundWindow reports success it did not have):
    borrow the input queue, drop the lock timeout, then bounce the window through
    minimize — restoring a minimized window is a raise no lock can refuse.
    """
    from ctypes import wintypes

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    _attached_raise(user32, kernel32, hwnd)
    if _is_foreground(user32, hwnd):
        return True

    # Attempt 2: zero the foreground lock timeout for the length of the call, then put
    # the user's setting back exactly as found.
    old = wintypes.DWORD()
    # pvParam is an out-pointer when reading and a raw value when writing, so both go
    # through c_void_p (a byref object is not accepted for a c_void_p argtype).
    got = bool(user32.SystemParametersInfoW(
        _SPI_GETFOREGROUNDLOCKTIMEOUT, 0,
        ctypes.cast(ctypes.byref(old), ctypes.c_void_p), 0))
    try:
        user32.SystemParametersInfoW(_SPI_SETFOREGROUNDLOCKTIMEOUT, 0,
                                     ctypes.c_void_p(0), _SPIF_SENDCHANGE)
        _attached_raise(user32, kernel32, hwnd)
    finally:
        if got:
            user32.SystemParametersInfoW(_SPI_SETFOREGROUNDLOCKTIMEOUT, 0,
                                         ctypes.c_void_p(old.value), _SPIF_SENDCHANGE)
    if _is_foreground(user32, hwnd):
        return True

    # Attempt 3: the blunt one. Visible flicker, so it is never the first try — but a
    # restore from minimized activates the window without needing foreground rights.
    user32.ShowWindow(hwnd, _SW_MINIMIZE)
    user32.ShowWindow(hwnd, _SW_RESTORE)
    return _is_foreground(user32, hwnd)


# --------------------------------------------------------------------------- #
# public surface
# --------------------------------------------------------------------------- #
def resolve_windows(pids: List[int]) -> Dict[int, int]:
    """{pid: hwnd} for every pid whose terminal window could be found (Windows only).

    One window enumeration for the whole batch — the caller needs the full mapping
    anyway to tell whether two sessions share a window.
    """
    if sys.platform != "win32" or not pids:
        return {}
    try:
        user32, _kernel32, proc = _win32()
        index = _windows_by_pid(user32, proc)
    except Exception:
        return {}
    found: Dict[int, int] = {}
    for pid in pids:
        try:
            hwnd = _terminal_window(user32, index, int(pid))
        except Exception:
            hwnd = None
        if hwnd:
            found[int(pid)] = hwnd
    return found


def foreground_window() -> Optional[int]:
    """The window handle currently on top, or None (Windows only; never raises).

    The screen watcher uses this to tell which live Claude terminal the user was actually
    looking at when they hit the hotkey — a foreground match is the strongest targeting
    signal (``packs/screenwatch.yaml`` weights it highest).
    """
    if sys.platform != "win32":
        return None
    try:
        user32, _kernel32, _proc = _win32()
        hwnd = int(user32.GetForegroundWindow() or 0)
        return hwnd or None
    except Exception:
        return None


def focus_pid(pid: int, siblings: Optional[List[int]] = None) -> dict:
    """Raise the terminal window hosting `pid`.

    `siblings` are other live pids to test for window sharing, so the caller can say
    "raised the window, but it holds another session's tab too". Returns
    ``{"ok", "how", "hwnd", "title", "shared_with", "error"}`` and never raises.
    """
    if sys.platform == "darwin":
        # No per-window addressing on Terminal.app; app-level activation is the honest
        # best effort (the same call the launcher already makes).
        try:
            subprocess.Popen(["osascript", "-e",
                              'tell application "Terminal" to activate'])
            return {"ok": True, "how": "app", "hwnd": 0, "title": "", "shared_with": []}
        except Exception as exc:
            return {"ok": False, "how": "app", "error": str(exc), "shared_with": []}
    if sys.platform != "win32":
        return {"ok": False, "how": "unsupported", "shared_with": [],
                "error": f"window focus is not supported on {sys.platform}"}

    others = [int(p) for p in (siblings or []) if int(p) != int(pid)]
    resolved = resolve_windows([int(pid), *others])
    hwnd = resolved.get(int(pid))
    if not hwnd:
        return {"ok": False, "how": "window", "shared_with": [],
                "error": "no terminal window found for this session"}
    shared = [p for p, h in resolved.items() if h == hwnd and p != int(pid)]
    try:
        user32, kernel32, _proc = _win32()
        ok = _force_foreground(user32, kernel32, hwnd)
        title = _title_of(user32, hwnd)
    except Exception as exc:
        return {"ok": False, "how": "window", "hwnd": hwnd, "shared_with": shared,
                "error": str(exc)}
    return {"ok": ok, "how": "window", "hwnd": hwnd, "title": title,
            "shared_with": shared,
            "error": "" if ok else "the window was raised but did not take focus"}
