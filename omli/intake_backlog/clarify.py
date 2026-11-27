"""Deterministic clarify engine — which questions a backlog item still owes (Primitive 2 pre).

The checklist is DATA (``packs/backlog_intake.yaml``); this module knows only the generic
shape: a question applies when its ``when`` clause matches the item's answers, and is open
when its answer is empty. ``is_ready`` is the sorting gate — an item enters the backlog as
``ready`` only when every applicable ``required_for_ready`` question is answered; otherwise
it waits as ``clarifying``. No model is involved anywhere in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PACK = _ROOT / "packs" / "backlog_intake.yaml"

_KINDS = ("project", "enum", "text")


@dataclass(frozen=True)
class Question:
    field: str
    prompt: str
    kind: str                                # project | enum | text
    options: tuple[str, ...]                 # enum only
    required_for_ready: bool
    when: Optional[tuple[str, str]]          # (field, equals-value) or None
    dynamic: str = ""                        # suggestion-provider id ('' = none); see options.py


@dataclass(frozen=True)
class Checklist:
    pack_version: str
    scope_levels: tuple[dict, ...]           # [{id, label}]
    questions: tuple[Question, ...]


def load_checklist(path: str | Path | None = None) -> Checklist:
    """Load the clarify checklist pack (DATA). Fails loud if malformed (default-deny)."""
    p = Path(path) if path else _DEFAULT_PACK
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        raise ValueError(f"backlog intake pack {p}: needs a 'questions' list")
    questions: list[Question] = []
    for item in data["questions"]:
        if not isinstance(item, dict) or not item.get("field"):
            continue
        kind = str(item.get("kind", "text"))
        if kind not in _KINDS:
            raise ValueError(f"backlog intake pack {p}: question "
                             f"{item['field']!r} has unknown kind {kind!r}")
        when_raw = item.get("when")
        when: Optional[tuple[str, str]] = None
        if isinstance(when_raw, dict) and when_raw.get("field"):
            when = (str(when_raw["field"]), str(when_raw.get("equals", "")))
        questions.append(Question(
            field=str(item["field"]),
            prompt=str(item.get("prompt", "")),
            kind=kind,
            options=tuple(str(o) for o in (item.get("options") or [])),
            required_for_ready=bool(item.get("required_for_ready", False)),
            when=when,
            dynamic=str(item.get("dynamic", "") or ""),
        ))
    if not questions:
        raise ValueError(f"backlog intake pack {p}: 'questions' is empty")
    levels = tuple(
        {"id": str(lv.get("id", "")), "label": str(lv.get("label", lv.get("id", "")))}
        for lv in (data.get("scope_levels") or []) if isinstance(lv, dict) and lv.get("id")
    )
    return Checklist(
        pack_version=str((data.get("metadata") or {}).get("pack_version", "")),
        scope_levels=levels,
        questions=tuple(questions),
    )


def answer_of(item: Mapping[str, Any], field: str) -> str:
    """The item's current answer for a question field ('' when unanswered).

    ``project`` is the item's own top-level field (the dump board already owns it);
    every other field lives under ``item['answers']``.
    """
    if field == "project":
        return str(item.get("project", "") or "").strip()
    answers = item.get("answers")
    if not isinstance(answers, Mapping):
        return ""
    return str(answers.get(field, "") or "").strip()


def _applies(item: Mapping[str, Any], q: Question) -> bool:
    if q.when is None:
        return True
    field, expected = q.when
    return answer_of(item, field) == expected


def open_questions(item: Mapping[str, Any], checklist: Checklist) -> list[Question]:
    """Applicable questions the item has not answered yet — pure and deterministic."""
    return [q for q in checklist.questions if _applies(item, q) and not answer_of(item, q.field)]


def is_ready(item: Mapping[str, Any], checklist: Checklist) -> bool:
    """True when no applicable required-for-ready question is open."""
    return not any(q.required_for_ready for q in open_questions(item, checklist))


def question_dicts(questions: list[Question]) -> list[dict]:
    """JSON-safe view of questions for the API/GUI."""
    return [
        {
            "field": q.field,
            "prompt": q.prompt,
            "kind": q.kind,
            "options": list(q.options),
            "required_for_ready": q.required_for_ready,
            "when": {"field": q.when[0], "equals": q.when[1]} if q.when else None,
            "dynamic": q.dynamic,
        }
        for q in questions
    ]
