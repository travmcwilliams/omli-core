"""Note-watcher AI — ambient capture that proposes atomic notes, keeping no screenshot.

The rethink (docs/design/notes-tool-usage.md): you never *take* a note. The watcher
observes the screen on a trigger, extracts the single note-worthy idea, and drops a
PROPOSED note into a review stream. Nothing enters the note store without a human keep.

Privacy is structural, not a setting:

  * EPHEMERAL — the screenshot is grabbed into memory, handed to the extractor, and its
    bytes are discarded in a `finally`. It is never written to disk, so there is no file
    to delete. `screenshot_discarded` is always True on a proposal.
  * FAIL-CLOSED — extracted text passes a sensitivity check BEFORE it can become a
    proposal. CUI / PII / credential markers drop the capture entirely; sensitive screen
    content is never surfaced as a note.
  * PROPOSE-ONLY — a capture yields a ProposedNote in a review queue (var/note_proposals
    .jsonl), NOT a note. `keep_proposal` is the human act that mints the real note.

The extractor is injectable (the vision model seam in production; a stub in tests), so
this module has no hard dependency on a running model or a display.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from omli.notes.store import make_note, new_id, notes_dir, save_note

# extractor: raw PNG bytes -> {"title","distill","text","source"} (or {} to skip)
Extractor = Callable[[bytes], dict]

# Fail-closed markers — if the extracted TEXT trips these, the capture is dropped.
# Mirrors omli.dump.classify's CUI/PII intent; kept local so a screen grab is judged
# without a model call (a sensitivity gate must be deterministic).
_SENSITIVE = re.compile(
    r"\b(\d{3}-\d{2}-\d{4}|social security|passport|routing number|account number|"
    r"password|passwd|api[_-]?key|secret[_-]?key|bearer |private key|seed phrase|"
    r"CUI|controlled unclassified|ITAR|FOUO|noforn|\bSSN\b|CVV|"
    r"\b\d{13,19}\b)\b", re.I)                       # long digit runs ~ card/acct numbers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Ephemeral capture — bytes only, never a file
# --------------------------------------------------------------------------- #
def capture_screen_png() -> Optional[bytes]:
    """Grab the screen into PNG bytes in memory. Returns None where no display exists
    (headless / CI). The bytes never touch disk — the caller discards them after extract."""
    try:
        from PIL import ImageGrab
    except Exception:
        return None
    try:
        img = ImageGrab.grab()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
        img.close()
        buf.close()
        return data
    except Exception:
        return None


def looks_sensitive(text: str) -> bool:
    """True when extracted text trips a fail-closed sensitivity marker."""
    return bool(_SENSITIVE.search(text or ""))


# --------------------------------------------------------------------------- #
# Proposed notes — a review queue, NOT the note store
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ProposedNote:
    id: str
    title: str
    distill: str
    source: str                          # app/window hint + how it was captured
    captured_at: str
    status: str = "proposed"             # proposed | kept | dismissed
    kept_note_id: str = ""               # set when a human keeps it
    screenshot_discarded: bool = True    # always — the grab was never persisted
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ProposedNote":
        known = {f: d.get(f) for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        known["id"] = str(d.get("id", ""))
        known["meta"] = dict(d.get("meta") or {})
        return cls(**known)  # type: ignore[arg-type]


def _queue_path(root: Optional[Path]) -> Path:
    return notes_dir(root).parent / "note_proposals.jsonl"


def _load_queue(root: Optional[Path]) -> list[dict]:
    p = _queue_path(root)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _write_queue(root: Optional[Path], rows: list[dict]) -> None:
    p = _queue_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows),
                 encoding="utf-8")


def _enqueue(root: Optional[Path], proposal: ProposedNote) -> None:
    rows = _load_queue(root)
    rows.append(proposal.to_dict())
    _write_queue(root, rows)


def list_proposals(root: Optional[Path] = None, *,
                   status: Optional[str] = "proposed") -> list[ProposedNote]:
    rows = [ProposedNote.from_dict(r) for r in _load_queue(root)]
    if status:
        rows = [p for p in rows if p.status == status]
    rows.sort(key=lambda p: p.captured_at, reverse=True)
    return rows


def _update_status(root: Optional[Path], pid: str, *, status: str,
                   kept_note_id: str = "") -> Optional[ProposedNote]:
    rows = _load_queue(root)
    out, hit = [], None
    for r in rows:
        if r.get("id") == pid:
            r = {**r, "status": status}
            if kept_note_id:
                r["kept_note_id"] = kept_note_id
            hit = ProposedNote.from_dict(r)
        out.append(r)
    if hit is not None:
        _write_queue(root, out)
    return hit


# --------------------------------------------------------------------------- #
# The core: capture -> extract -> redact -> propose -> discard
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CaptureResult:
    ok: bool
    reason: str                          # "proposed" | "no-capture" | "empty" | "sensitive"
    proposal: Optional[ProposedNote] = None


def propose_from_fields(*, title: str, distill: str, source: str = "screen",
                        root: Optional[Path] = None, now: Optional[str] = None,
                        proposal_id: Optional[str] = None, extra_text: str = "",
                        meta: Optional[dict[str, Any]] = None) -> CaptureResult:
    """Enqueue a PROPOSED note from already-extracted fields — no screenshot involved.

    Used by propose_from_screen after the grab/extract/discard sandwich, and by
    screenwatch so a hotkey capture lands on the same ``var/note_proposals.jsonl``
    sink (Notes N1 — one queue, not two). Still fail-closed on empty/sensitive text.
    """
    ts = now or _now()
    title = str(title or "").strip()
    distill = str(distill or "").strip()
    if not (title or distill):
        return CaptureResult(False, "empty")
    if looks_sensitive(" ".join((title, distill, extra_text or ""))):
        return CaptureResult(False, "sensitive")
    pid = proposal_id or ("prop-" + new_id(title or "screen", salt=ts).split("-", 1)[-1])
    proposal = ProposedNote(
        id=pid,
        title=title or (distill[:60] if distill else "Screen capture"),
        distill=distill, source=source, captured_at=ts,
        meta={"extracted_from": "screen-watch", **dict(meta or {})})
    _enqueue(root, proposal)
    return CaptureResult(True, "proposed", proposal)


def propose_from_screen(*, extractor: Extractor, root: Optional[Path] = None,
                        source_hint: str = "screen", now: Optional[str] = None,
                        image_bytes: Optional[bytes] = None) -> CaptureResult:
    """One ambient capture. Grabs the screen (unless bytes are injected), extracts the
    note-worthy idea, drops the bytes, and enqueues a PROPOSED note — unless the content
    is empty or trips the sensitivity gate. The screenshot is never persisted."""
    ts = now or _now()
    data = image_bytes if image_bytes is not None else capture_screen_png()
    if not data:
        return CaptureResult(False, "no-capture")

    try:
        ctx = extractor(data) or {}
    finally:
        data = None                      # discard the screenshot bytes, always

    return propose_from_fields(
        title=str(ctx.get("title") or ""),
        distill=str(ctx.get("distill") or ""),
        source=str(ctx.get("source") or source_hint),
        root=root, now=ts,
        extra_text=str(ctx.get("text") or ""),
        meta={"extracted_from": "screen-watch"})


# --------------------------------------------------------------------------- #
# Human curation — the only path from proposal to a real note
# --------------------------------------------------------------------------- #
def keep_proposal(pid: str, root: Optional[Path] = None, *,
                  title: Optional[str] = None, distill: Optional[str] = None,
                  body: str = "", reindex: bool = True):
    """Mint a real, entity-stamped note from a proposal (the human keep). Optionally
    override the title/distill (the 'refine' path). Returns the created Note."""
    proposal = next((p for p in list_proposals(root, status=None) if p.id == pid), None)
    if proposal is None:
        raise LookupError(f"no proposal {pid!r}")
    note = make_note(title if title is not None else proposal.title,
                     body=body, distill=distill if distill is not None else proposal.distill,
                     tags=("captured",), sensitivity="")
    save_note(note, root)
    if reindex:
        from omli.notes.index import reindex as _reindex
        _reindex(note, root)
    _update_status(root, pid, status="kept", kept_note_id=note.id)
    return note


def dismiss_proposal(pid: str, root: Optional[Path] = None) -> Optional[ProposedNote]:
    return _update_status(root, pid, status="dismissed")


# --------------------------------------------------------------------------- #
# Default extractor over the vision-model seam (falls back cleanly)
# --------------------------------------------------------------------------- #
_VISION_PROMPT = (
    "You are a note-taker watching a user's screen. From this screenshot, extract the "
    "SINGLE most note-worthy idea, fact, or task — one atomic concept. Ignore window "
    "chrome, menus, and decoration. Reply as compact JSON: "
    '{"title": "<=8 words", "distill": "one sentence in plain language", '
    '"source": "app or context if obvious"}. If nothing is note-worthy, reply {}.')


def vision_extractor(vision_gen: Callable[[str, list], str]) -> Extractor:
    """Wrap OMLi's vision_gen (prompt, images)->text into an Extractor. The model never
    decides to persist — it only proposes; the redaction gate and the human keep are the
    real controls."""
    import base64

    def _extract(data: bytes) -> dict:
        b64 = base64.b64encode(data).decode("ascii")
        try:
            raw = vision_gen(_VISION_PROMPT, [b64])
        except Exception:
            return {}
        m = re.search(r"\{.*\}", raw or "", re.S)
        if not m:
            return {}
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            return {}
        return obj if isinstance(obj, dict) else {}

    return _extract
