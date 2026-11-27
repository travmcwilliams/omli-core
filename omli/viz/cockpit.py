"""The Brain Cockpit — one turn of relay-through-the-brain + debate.

The main screen's brain mediates a small pipeline between two voices:

    you  ->  🦙 llama drafts (RAG over OMLi + project data)
             ->  🎩 Claude critiques / refines / debates the draft   =>  the answer
                 ->  🎩 Claude proposes 3-4 clickable next-step options
                     ->  you pick one (or type) -> next turn

The llama draft reuses `omli.viz.chat.answer_question` (grounded retrieval + local model,
with an offline fallback), so the draft is anchored in the hub's own corpus. The senior
critique is reached through `omli.engines.run.run_headless_turn` (GFS-4: policy pack
chooses the engine — default claude). To keep senior-partner usage to ONE call per turn,
it returns both the refined answer and the follow-up choices in a single structured
reply that we parse here (with a safe fallback).

When the user opts in (the cockpit's 🌐 toggle, or a message that literally asks to
search the web), one deterministic internet search (`omli.viz.websearch`) runs BEFORE
the models and its results are handed to both voices as labelled extra context. Off by
default (local-first), fails soft to no results, and the `search` seam is injectable.

## Answering a session's question here

A finished session asks how to proceed as a pending ``Spec`` (:mod:`omli.comms.roundtrip`),
normally answered in Slack. The same Spec is answerable HERE — one write path
(:func:`omli.comms.reply.answer_question`), two input surfaces. Options are rendered
deterministically and never pass through a model; "pending" is derived from the chain.

Both model seams are injectable, so the whole pipeline runs offline under test. The
character "thought bubbles" (corny, throttled dad jokes about what each side is doing) are
chosen deterministically from local pools — free, offline-safe, and no extra model calls.
"""

from __future__ import annotations

import zlib
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from omli.viz.chat import answer_question
from omli.viz.websearch import Search, render_web_context, wants_web_search

_REPO = Path(__file__).resolve().parents[2]

# generate: prompt -> completion (an Ollama model's `.generate`; tests inject a stub).
Generate = Callable[[str], str]
# run_claude: (prompt, cwd) -> (ok, text)  (omli.viz.claude_cli.run_claude; injectable).
RunClaude = Callable[[str, Path], tuple[bool, str]]

_MAX_CHOICES = 4
_MAX_CHOICE_LEN = 120

# Corny, activity-flavoured one-liners. Each pool is keyed by the phase the character is
# in, so a bubble reflects what it is actually doing — while still being a groaner.
_LLAMA_JOKES = {
    "thinking": [
        "Rummaging through the OMLi archives — this is un-baa-lievably organized.",
        "Retrieving context… no need to herd me, I've got the whole flock indexed.",
        "Chewing on your question and the project data. High fiber, high signal.",
        "Consulting the corpus. I never spit — except hot takes grounded in your repos.",
        "Warming up the wool-and-retrieval engine. Prob-a-bly relevant, definitely fuzzy.",
    ],
    "done": [
        "Draft's done and it's shear genius. Over to the fancy hat.",
        "There's my first pass — no alpacas were harmed in its making.",
        "Handing my homework to Claude. Please grade on a curve, I'm just a llama.",
    ],
}
_CLAUDE_JOKES = {
    "thinking": [
        "Adjusting my hat and the llama's grammar. Both are load-bearing.",
        "Refining the draft. I tip my hat to the llama — briefly, it's staying on.",
        "Debating the llama in my head. So far the mustache is winning.",
        "Polishing this until it shines. My standards are high; so is my hat.",
        "Critiquing, refining, and resisting a pun. Two out of three isn't bad.",
    ],
    "done": [
        "Answer refined and choices served. That's a wrap — hat still on.",
        "Ta-da. I'd doff my hat, but then how would you know it's me?",
        "Done. The llama drafted, I directed — a classic buddy picture.",
    ],
}


# --- dad-joke bubbles -------------------------------------------------------

def _seed(text: str, salt: int) -> int:
    """Stable, unsalted seed (Python's builtin hash is randomized per process)."""
    return zlib.crc32((text or "").encode("utf-8")) + salt


def pick_joke(who: str, phase: str, seed: int) -> str:
    """Deterministically pick a character's bubble line for a phase."""
    pool = (_LLAMA_JOKES if who == "llama" else _CLAUDE_JOKES).get(phase, [])
    if not pool:
        return ""
    return pool[seed % len(pool)]


# --- Claude prompt + parsing ------------------------------------------------

def _render_history(history: Optional[list[dict[str, Any]]], limit: int = 6) -> str:
    if not history:
        return ""
    turns = []
    for turn in history[-limit:]:
        role = "User" if str(turn.get("role")) == "user" else "Assistant"
        text = " ".join(str(turn.get("text", "")).split())
        if text:
            turns.append(f"{role}: {text}")
    return "\n".join(turns)


def build_claude_prompt(user_message: str, llama_draft: str,
                        history: Optional[list[dict[str, Any]]],
                        screen: Optional[dict[str, Any]] = None,
                        web_results: Optional[list[dict[str, Any]]] = None) -> str:
    convo = _render_history(history)
    convo_block = f"CONVERSATION SO FAR:\n{convo}\n\n" if convo else ""
    from omli.viz.chat import _render_screen
    screen_line = _render_screen(screen)
    screen_block = f"CURRENT SCREEN:\n{screen_line}\n\n" if screen_line else ""
    web_block = ""
    if web_results:
        rendered = render_web_context(web_results)
        if rendered:
            web_block = ("WEB SEARCH RESULTS (from an internet search the user asked "
                         "for — cite the URL when you rely on one):\n"
                         f"{rendered}\n\n")
    return (
        "You are Claude, the senior partner in the OMLi hub's 'brain'. A local llama model "
        "produced a first-draft answer to the user's message, grounded in the OMLi project "
        "corpus. Critique and improve it: keep what is right, fix what is wrong or vague, "
        "add what is missing, and be honest about uncertainty. Do not merely restate the "
        "draft.\n\n"
        f"{convo_block}"
        f"{screen_block}"
        f"{web_block}"
        f"USER MESSAGE:\n{user_message}\n\n"
        f"LLAMA'S DRAFT:\n{llama_draft}\n\n"
        "Reply in EXACTLY this format:\n"
        "ANSWER:\n"
        "<your refined answer, concise and concrete>\n"
        "CHOICES:\n"
        "1. <a specific next step the user might pick>\n"
        "2. <another distinct next step>\n"
        "3. <another distinct next step>\n"
        "(3-4 choices, each a short imperative phrase under 12 words)"
    )


_FALLBACK_CHOICES = [
    "Tell me more about that",
    "What are the risks or unknowns?",
    "Turn this into a concrete next step",
    "Ask the llama to dig deeper",
]


def parse_claude(text: str) -> tuple[str, list[str]]:
    """Split Claude's reply into (answer, choices). Robust to missing sections."""
    raw = (text or "").strip()
    if not raw:
        return "", list(_FALLBACK_CHOICES)

    lower = raw.lower()
    idx = lower.rfind("choices:")
    if idx == -1:
        return _strip_answer_label(raw), list(_FALLBACK_CHOICES)

    answer = _strip_answer_label(raw[:idx].strip())
    choices: list[str] = []
    for line in raw[idx + len("choices:"):].splitlines():
        item = line.strip()
        if not item:
            continue
        # strip leading "1." / "1)" / "-" / "*" bullets
        while item and (item[0].isdigit() or item[0] in ".)-*• \t"):
            item = item[1:]
        item = item.strip()
        if item:
            choices.append(item[:_MAX_CHOICE_LEN])
        if len(choices) >= _MAX_CHOICES:
            break
    return (answer or raw), (choices or list(_FALLBACK_CHOICES))


def _strip_answer_label(text: str) -> str:
    stripped = text.lstrip()
    if stripped[:7].lower() == "answer:":
        return stripped[7:].strip()
    return text.strip()


# --- pending session questions ----------------------------------------------
# The other half of the round trip. Nothing here writes except answer_pending, and that
# delegates: the write lives in omli.comms.reply, once, for both surfaces.

def pending_questions(store: Any) -> list[Any]:
    """Session questions still awaiting an answer, oldest first.

    Derived from the chain alone: a ``Spec`` written by the round trip with no
    ``DecisionRecord`` successor. Oldest first because the oldest is the one whose Slack
    window is closest to expiring, so it is the one this surface most needs to show.
    """
    from omli.comms.roundtrip import PACK_NAME
    from omli.viz.decisions import is_pending

    open_specs = [s for s in store.by_kind("Spec")
                  if s.provenance.pack_name == PACK_NAME and is_pending(store, s)]
    return sorted(open_specs, key=lambda s: s.created_at)


def question_view(spec: Any) -> dict[str, Any]:
    """One pending question, shaped for the surface. Payload data only — no interpretation."""
    p = spec.payload
    return {
        "spec_id": spec.id,
        "asked_at": spec.created_at,
        "project": str(p.get("project", "")),
        "branch": str(p.get("branch", "")),
        "summary": str(p.get("summary", "")),
        "options": [str(o) for o in (p.get("options") or ())],
        "work_item": str(p.get("work_item", "")),
        "wait_reason": str(p.get("wait_reason", "")),
    }


def pending_view(store: Any) -> list[dict[str, Any]]:
    """Every pending session question, for a surface that lists them without taking a turn."""
    return [question_view(spec) for spec in pending_questions(store)]


def answer_pending(store: Any, spec_id: str, choice: str, *,
                   answered_by: str, owner: str) -> Any:
    """Record an answer given HERE — through the Slack path's own writer, not beside it.

    `choice` is what the human clicked or typed, and it is mapped by the same exact-match
    rule Slack replies get: an exact index or an exact option label, or nothing is recorded.
    ``surface_authenticated=True`` says this surface established who the human is by its own
    means (the viz session), so the Slack window is not the authentication factor here.
    """
    from omli.comms.reply import answer_question as answer_session_question

    spec = store.get(spec_id)
    if spec is None or spec.kind != "Spec":
        raise ValueError(f"unknown pending question {spec_id!r}")
    return answer_session_question(
        spec, choice, store=store, answered_by=answered_by, owner=owner,
        answered_via="cockpit", surface_authenticated=True,
    )


# --- the turn ---------------------------------------------------------------

def cockpit_stream(
    user_message: str,
    *,
    history: Optional[list[dict[str, Any]]] = None,
    cwd: Optional[Path] = None,
    model: str = "",
    generate: Optional[Generate] = None,
    run_claude: Optional[RunClaude] = None,
    retrieve_root: Optional[Path] = None,
    screen: Optional[dict[str, Any]] = None,
    web: bool = False,
    search: Optional[Search] = None,
    store: Optional[Any] = None,
) -> Iterator[dict[str, Any]]:
    """Yield one brain turn as a sequence of phase events.

    Event types: start, [web_search, web_results,] llama_thinking, llama_draft,
    claude_thinking, claude_reply, [pending_question,] choices, done, error. Each *thinking*
    event carries a `bubble` line for that character. Blocking model work happens between
    yields, so an SSE layer can flush each phase to the browser as it lands.

    ``web=True`` (the cockpit's 🌐 toggle) — or a message that explicitly asks to
    search the web — runs one deterministic internet search first and grounds both
    voices in its results. Off by default; fails soft to no results.

    ``store`` opts this turn into the round trip's pending questions. When one is open, its
    options REPLACE the model's proposed follow-ups for this turn and ``answers_spec`` names
    the Spec they answer — so a click is an answer rather than a new prompt.
    """
    user_message = (user_message or "").strip()
    if not user_message:
        yield {"type": "error", "text": "empty message"}
        return

    turn = len(history or []) // 2
    seed = _seed(user_message, turn)

    yield {"type": "start", "message": user_message, "model": model}

    # 0) optional, user-opted internet search (deterministic — runs before any model).
    web_results: list[dict[str, Any]] = []
    if web or wants_web_search(user_message):
        yield {"type": "web_search", "query": user_message}
        searcher = search or _default_search
        try:
            web_results = list(searcher(user_message) or [])
        except Exception:
            web_results = []
        yield {"type": "web_results", "results": web_results, "ok": bool(web_results)}

    # 1) llama drafts, grounded in the OMLi corpus (+ any web results).
    yield {"type": "llama_thinking", "who": "llama",
           "bubble": pick_joke("llama", "thinking", seed)}
    draft_res = answer_question(user_message, history=history,
                               generate=generate, root=retrieve_root, screen=screen,
                               web_results=web_results or None)
    draft = str(draft_res.get("answer", "")).strip()
    yield {"type": "llama_draft", "who": "llama", "text": draft,
           "source": draft_res.get("source", "offline"),
           "sources": draft_res.get("sources", []),
           "bubble": pick_joke("llama", "done", seed)}

    # 2) Claude critiques/refines the draft and proposes the next choices (one call).
    yield {"type": "claude_thinking", "who": "claude",
           "bubble": pick_joke("claude", "thinking", seed)}
    runner = run_claude or _default_run_claude
    ok, ctext = runner(build_claude_prompt(user_message, draft, history, screen,
                                           web_results or None),
                       cwd or _REPO)
    if ok:
        answer, choices = parse_claude(ctext)
    else:
        # Claude unreachable: fall back to the llama's draft as the answer.
        answer = draft or "No answer is available — no model is reachable right now."
        choices = list(_FALLBACK_CHOICES)
    yield {"type": "claude_reply", "who": "claude", "ok": ok, "text": answer,
           "bubble": pick_joke("claude", "done", seed)}

    # 3) a session's own question, if one is open, takes the choices surface. Deterministic:
    # read from the chain, rendered verbatim, never routed through a model.
    answers_spec = ""
    question = None
    if store is not None:
        try:
            open_questions = pending_questions(store)
        except Exception:                      # a store hiccup must not cost the turn
            open_questions = []
        if open_questions:
            question = question_view(open_questions[0])
            if question["options"]:
                choices = list(question["options"])
                answers_spec = question["spec_id"]
            yield {"type": "pending_question", **question,
                   "open_count": len(open_questions)}
    yield {"type": "choices", "choices": choices, "answers_spec": answers_spec}
    yield {"type": "done", "answer": answer, "choices": choices,
           "answers_spec": answers_spec, "pending_question": question,
           "draft": draft, "claude_ok": ok}


def _default_run_claude(prompt: str, cwd: Path) -> tuple[bool, str]:
    """GFS-4: critique turn uses the headless_turn surface (pack → grok), not claude_cli."""
    from omli.engines.run import run_headless_turn

    return run_headless_turn(prompt, cwd)


def _default_search(query: str) -> list[dict[str, Any]]:
    from omli.viz.websearch import ddg_search
    return ddg_search(query)


def cockpit_turn(user_message: str, **kwargs: Any) -> dict[str, Any]:
    """Run a full turn and return the terminal result dict (drains cockpit_stream)."""
    last: dict[str, Any] = {"type": "error", "text": "no output"}
    draft = ""
    for ev in cockpit_stream(user_message, **kwargs):
        if ev.get("type") == "llama_draft":
            draft = str(ev.get("text", ""))
        last = ev
    if last.get("type") == "done":
        return {"ok": True, **last}
    return {"ok": False, "draft": draft, **last}
