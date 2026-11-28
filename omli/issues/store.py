"""IssueStore — append-only issue records with append-only resolution markers."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

ISSUES_LOG = "var/issues.jsonl"
SEVERITIES = ("low", "medium", "high", "critical")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Issue:
    """One immutable issue record. Resolution is a separate marker, never an edit."""

    text: str
    project: str = ""
    severity: str = "medium"
    source_refs: Tuple[str, ...] = ()
    actor: str = ""
    created_at: str = field(default_factory=_utc_now_iso)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}")

    def to_dict(self) -> dict:
        return {"type": "issue", "id": self.id, "text": self.text,
                "project": self.project, "severity": self.severity,
                "source_refs": list(self.source_refs), "actor": self.actor,
                "created_at": self.created_at}

    @classmethod
    def from_dict(cls, d: dict) -> "Issue":
        return cls(text=d.get("text", ""), project=d.get("project", ""),
                   severity=d.get("severity", "medium"),
                   source_refs=tuple(d.get("source_refs", []) or ()),
                   actor=d.get("actor", ""),
                   created_at=d.get("created_at", _utc_now_iso()),
                   id=d.get("id") or uuid.uuid4().hex)


class IssueStore:
    """Append-only store: issues + resolution markers, replayable from JSONL."""

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self._path = Path(path) if path else None
        self._issues: list[Issue] = []
        self._resolved_ids: set[str] = set()
        if self._path and self._path.exists():
            for line in self._path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") == "resolution":
                    self._resolved_ids.add(rec.get("issue_id", ""))
                elif rec.get("type") == "issue":
                    self._issues.append(Issue.from_dict(rec))

    def _write(self, rec: dict) -> None:
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def open_issue(self, text: str, *, project: str = "", severity: str = "medium",
                   source_refs: Tuple[str, ...] = (), actor: str = "") -> Issue:
        issue = Issue(text=text, project=project, severity=severity,
                      source_refs=source_refs, actor=actor)
        self._issues.append(issue)
        self._write(issue.to_dict())
        return issue

    def resolve(self, issue_id: str, *, actor: str = "human", note: str = "") -> bool:
        """Append a resolution marker; the issue line itself is never touched."""
        if not any(i.id == issue_id for i in self._issues):
            return False
        if issue_id not in self._resolved_ids:
            self._resolved_ids.add(issue_id)
            self._write({"type": "resolution", "issue_id": issue_id,
                         "resolved_at": _utc_now_iso(), "actor": actor, "note": note})
        return True

    def all(self) -> Tuple[Issue, ...]:
        return tuple(self._issues)

    def open(self) -> Tuple[Issue, ...]:
        return tuple(i for i in self._issues if i.id not in self._resolved_ids)

    def by_project(self, project: str) -> Tuple[Issue, ...]:
        return tuple(i for i in self._issues if i.project == project)
