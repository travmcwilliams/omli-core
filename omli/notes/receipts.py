"""Notes N2 — unread project-drop announcements and append-only read receipts.

Announcements stop when a receipt is appended. The delivered note file is never
mutated (Primitive 4).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List

RECEIPT_NAME = "read_receipts.jsonl"


def drops_dir(project_dir: str | Path) -> Path:
    return Path(project_dir) / ".aimli" / "notes"


def receipt_path(project_dir: str | Path) -> Path:
    return drops_dir(project_dir) / RECEIPT_NAME


def list_drops(project_dir: str | Path) -> List[Path]:
    folder = drops_dir(project_dir)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.glob("*.md") if p.is_file())


def read_receipts(project_dir: str | Path) -> set[str]:
    path = receipt_path(project_dir)
    if not path.is_file():
        return set()
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        note_id = str(row.get("note_id") or "")
        if note_id:
            seen.add(note_id)
    return seen


def unread_drops(project_dir: str | Path) -> List[Path]:
    seen = read_receipts(project_dir)
    return [p for p in list_drops(project_dir) if p.stem not in seen]


def mark_read(project_dir: str | Path, note_id: str) -> None:
    folder = drops_dir(project_dir)
    folder.mkdir(parents=True, exist_ok=True)
    row = {"note_id": note_id, "ts": datetime.now(timezone.utc).isoformat(),
           "event": "read_receipt"}
    with receipt_path(project_dir).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def announce_line(project_dir: str | Path) -> str:
    unread = unread_drops(project_dir)
    if not unread:
        return ""
    names = ", ".join(p.stem for p in unread[:8])
    return f"Unread note drops ({len(unread)}): {names}"
