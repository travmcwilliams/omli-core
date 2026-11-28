"""Backlog archive — which backlog items the user has hidden from the /backlog page.

A small mutable JSON file (``var/backlog_archive.json``), like the manual project
priority chain (``omli.viz.priority``): UI state that changes, not an append-only
artifact.

Archiving is a VIEW preference — "stop showing me this" — not a claim about the work.
The claim already exists and stays in the store as an attributable history event:
``dropped`` means "this should not be done". Conflating the two would be the lie; an
item can be archived because it is finished, superseded, or parked on a human step,
none of which is a drop.

Kept out of the artifact chain deliberately, for two reasons: hiding a card must not
read as a decision about the item, and it must work on ``promoted``/``dropped`` items,
which are structurally immutable in the store. Item ids are globally unique (a hash of
the dump ``source_ref``), so one flat set spans every project.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Iterable, Set

# Module-level so tests can monkeypatch it to a tmp path (the HUB_PATH/STORE_PATH seam).
ARCHIVE_FILE: Path = Path(__file__).resolve().parents[2] / "var" / "backlog_archive.json"
_LOCK = threading.RLock()


def archived_ids() -> Set[str]:
    """The set of archived item ids, or an empty set when nothing is archived."""
    with _LOCK:
        try:
            data = json.loads(Path(ARCHIVE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
    return {str(x) for x in data} if isinstance(data, list) else set()


def set_archived(iid: str, archived: bool) -> bool:
    """Archive or unarchive one item id. Returns the resulting state (idempotent)."""
    iid = str(iid).strip()
    if not iid:
        return False
    with _LOCK:
        current = archived_ids()
        if archived:
            current.add(iid)
        else:
            current.discard(iid)
        _write(current)
    return archived


def _write(ids: Iterable[str]) -> None:
    path = Path(ARCHIVE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(ids), indent=2), encoding="utf-8")
