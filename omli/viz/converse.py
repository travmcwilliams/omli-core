"""Cross-project conversation — two grok sessions plan toward a shared goal.

The user picks two registered projects and a goal. We open a HEADLESS grok session
in each project's working directory (`grok -p ... --cwd <dir>`), capture its reply,
and relay it to the other project as the next turn's input — back and forth for N
rounds. Each project keeps its own session memory across turns via `--continue`, so
it remembers what it already proposed.

Why headless and not visible terminals: to auto-converse we must capture each side's
output and feed it to the other. Interactive `wt` terminals can't be piped this way;
`grok -p` prints a single-turn reply to stdout and exits, which is exactly relayable.

Sessions run in PLAN mode with subagents disabled, so a planning conversation never
edits the repos it reasons about.

The loop itself is the canonical turn pump — `omli.conversation.run_conversation`
(Primitive 3 choreography). The driver holds no domain logic: it just calls our
injected `run_round` (one full A→B exchange) until the round bound is reached. We run
the pump on a worker thread and forward each turn to the caller through a queue, so the
server (omli/viz/server.py :: /api/converse/stream) can stream turns live over SSE.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Iterator

from omli.conversation import run_conversation

# Per-turn wall-clock budget. A grounded planning turn is ~15-40s; allow generous slack.
TURN_TIMEOUT = 300
# Clamp the requested round count so a runaway page can't burn unbounded model calls.
MAX_ROUNDS = 12
# Keep each reply tight so the conversation stays readable and turns stay cheap.
_WORD_CAP_OPEN = 200
_WORD_CAP_REPLY = 180


class _TurnFailed(Exception):
    """A grok turn errored; carries the message and ends the pump cleanly."""


def _grok_bin() -> str | None:
    return shutil.which("grok") or shutil.which("grok.exe")


def _run_turn(cwd: Path, prompt: str, continue_session: bool,
              timeout: int = TURN_TIMEOUT) -> tuple[bool, str]:
    """Invoke one headless grok turn in `cwd`; return (ok, text). Never raises."""
    grok = _grok_bin()
    if grok is None:
        return False, "(grok CLI not found on PATH)"
    # Pass the prompt via a UTF-8 file, NOT argv. On Windows the process command
    # line is encoded in the active code page, which mangles non-ASCII (em-dashes,
    # smart quotes) when one agent's reply is relayed into the other's prompt —
    # observed as `—` arriving as `â€"`. `--prompt-file` reads bytes we control.
    fd, ppath = tempfile.mkstemp(prefix="omli_converse_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        cmd = [grok, "--prompt-file", ppath, "--cwd", str(cwd),
               "--permission-mode", "plan", "--no-subagents"]
        if continue_session:
            cmd.append("--continue")  # keyed off --cwd: resumes this project's session
        try:
            # encoding=utf-8 so grok's UTF-8 stdout decodes cleanly regardless of locale.
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f"(timed out after {timeout}s)"
        except Exception as exc:  # missing exe, OS error, etc.
            return False, f"(failed to launch grok: {exc})"
    finally:
        try:
            os.unlink(ppath)
        except OSError:
            pass
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        err_lines = (proc.stderr or "").strip().splitlines()
        tail = err_lines[-1] if err_lines else f"exit {proc.returncode}"
        return False, out or f"(grok error: {tail})"
    return (True, out) if out else (False, "(grok returned an empty reply)")


def _opening_prompt(self_id: str, other_id: str, goal: str) -> str:
    return (
        f'You represent the software project "{self_id}" — its code is in this working '
        f'directory. You are starting a planning conversation with another project, '
        f'"{other_id}", toward a shared goal.\n\n'
        f"SHARED GOAL: {goal}\n\n"
        f"Develop a concise initial plan (5-8 bullets) for how THIS project would "
        f"contribute, grounded in what actually exists in this repo. End with ONE "
        f"specific question or request for {other_id}. Keep it under ~{_WORD_CAP_OPEN} "
        f"words. This is a discussion only — do NOT edit, create, or run anything."
    )


def _reply_prompt(self_id: str, other_id: str, goal: str, other_text: str,
                  guidance: str = "") -> str:
    note = ""
    if guidance:
        note = ("\n\nFACILITATOR NOTE (from the human steering this conversation — treat "
                f"it as a direction you must honor going forward): {guidance}\n")
    return (
        f'You represent the project "{self_id}", in conversation with "{other_id}" '
        f"toward this shared goal:\n\nSHARED GOAL: {goal}\n\n"
        f'"{other_id}" just said:\n---\n{other_text}\n---\n'
        f"{note}\n"
        f"Respond as {self_id}: refine your plan in light of this, directly address "
        f"their question or request, and raise the next concrete point. Keep it under "
        f"~{_WORD_CAP_REPLY} words. Discussion only — do NOT edit, create, or run anything."
    )


def converse(id_a: str, path_a: Path, id_b: str, path_b: Path,
             goal: str, rounds: int, *, seed_last: str = "", resume: bool = False,
             guidance: str = "", round_offset: int = 0) -> Iterator[dict]:
    """Yield conversation events as two projects plan toward `goal`.

    A "round" is one full exchange (A then B), so `rounds` produces `rounds * 2` turns.
    Events: start, turn_start, turn, error, complete. Each `turn` carries the reply text.
    The canonical pump runs on a worker thread; this generator drains its events from a
    queue so the server can flush each one to the browser as it happens.

    Continuation: when `resume` is set, both projects resume their existing grok session
    (`--continue` from the very first turn, keyed off `--cwd`) and the pump is seeded with
    `seed_last` (the other side's last message) so A picks up responding to B. `guidance`
    is an optional human steering note injected into the first resumed turn; `round_offset`
    keeps the displayed round/turn numbers continuing from the prior transcript.
    """
    rounds = max(1, min(MAX_ROUNDS, int(rounds)))
    sides = [(id_a, path_a), (id_b, path_b)]
    q: "queue.Queue[dict | None]" = queue.Queue()
    state = {"last": seed_last or "",
             "spoken": {id_a: bool(resume), id_b: bool(resume)},
             "guidance": guidance if resume else ""}

    def do_turn(turn: int, round_no: int, self_id: str, cwd: Path, other_id: str) -> None:
        q.put({"type": "turn_start", "turn": turn, "round": round_no,
               "speaker": self_id, "to": other_id})
        if not state["last"]:
            prompt = _opening_prompt(self_id, other_id, goal)
        else:
            prompt = _reply_prompt(self_id, other_id, goal, state["last"],
                                   guidance=state["guidance"])
            state["guidance"] = ""  # only the first resumed turn carries the note
        ok, text = _run_turn(cwd, prompt, continue_session=state["spoken"][self_id])
        state["spoken"][self_id] = True
        q.put({"type": "turn", "turn": turn, "round": round_no,
               "speaker": self_id, "to": other_id, "ok": ok, "text": text})
        if not ok:
            raise _TurnFailed(text)
        state["last"] = text

    def run_round(i: int, _last) -> str:
        # One round == one full A→B exchange (two turns).
        for j, (self_id, cwd) in enumerate(sides):
            other_id = sides[(j + 1) % 2][0]
            do_turn(turn=(i + round_offset) * 2 + j, round_no=i + 1 + round_offset,
                    self_id=self_id, cwd=cwd, other_id=other_id)
        return state["last"]

    def worker() -> None:
        try:
            # No convergence predicate in fixed-N mode: the round bound governs.
            run_conversation(run_round, lambda: False, max_rounds=rounds)
            q.put({"type": "complete", "turns": rounds * 2})
        except _TurnFailed as exc:
            q.put({"type": "error", "text": str(exc)})
        except Exception as exc:  # never let the worker die silently
            q.put({"type": "error", "text": f"({type(exc).__name__}: {exc})"})
        finally:
            q.put(None)  # sentinel: drain complete

    yield {"type": "start", "a": id_a, "b": id_b, "goal": goal, "rounds": rounds}
    threading.Thread(target=worker, daemon=True).start()
    while True:
        ev = q.get()
        if ev is None:
            break
        yield ev
