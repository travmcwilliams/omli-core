"""Pull readable text from a dropped file so the classifier reads real content, not just a
filename. Text-native types use stdlib; PDF/DOCX/XLSX use the viz-extra parsers (pypdf /
python-docx / openpyxl). Every path FAILS CLOSED: a missing parser, a decode error, or a
corrupt file yields an empty extraction tagged ``metadata-only`` — never a crash, so a bad
drop degrades to filename-only classification instead of breaking the board.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_MAX_CHARS = 4000          # cap forwarded to the model — one giant file can't blow up the call
_MAX_ROWS = 30             # tabular peek depth


@dataclass(frozen=True)
class ExtractResult:
    text: str
    method: str                       # "text" | "pdf" | "docx" | "xlsx" | "csv" | "json" | "metadata-only"
    truncated: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


def _clip(text: str, method: str, meta: dict[str, Any] | None = None) -> ExtractResult:
    text = (text or "").strip()
    truncated = len(text) > _MAX_CHARS
    return ExtractResult(text[:_MAX_CHARS], method, truncated, meta or {})


def _plain(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _csv_peek(data: bytes) -> str:
    rows = list(csv.reader(io.StringIO(_plain(data))))
    head = rows[:_MAX_ROWS]
    return "\n".join(", ".join(r) for r in head)


def _json_peek(data: bytes) -> str:
    obj = json.loads(_plain(data))
    return json.dumps(obj, indent=2)[:_MAX_CHARS]


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader                       # viz extra
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _docx_text(data: bytes) -> str:
    import docx                                        # python-docx, viz extra
    doc = docx.Document(io.BytesIO(data))
    return "\n".join(p.text for p in doc.paragraphs if p.text)


def _xlsx_peek(data: bytes) -> str:
    import openpyxl                                    # viz extra
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out: list[str] = []
    for ws in wb.worksheets:
        out.append(f"# sheet: {ws.title}")
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= _MAX_ROWS:
                break
            out.append(", ".join("" if c is None else str(c) for c in row))
    return "\n".join(out)


# ext -> (method, extractor). Text-native ones never raise on missing deps.
_EXTRACTORS = {
    "txt": ("text", _plain), "text": ("text", _plain), "log": ("text", _plain),
    "md": ("text", _plain), "markdown": ("text", _plain),
    "csv": ("csv", _csv_peek), "tsv": ("csv", _csv_peek),
    "json": ("json", _json_peek), "ndjson": ("text", _plain),
    "pdf": ("pdf", _pdf_text),
    "docx": ("docx", _docx_text),
    "xlsx": ("xlsx", _xlsx_peek), "xlsm": ("xlsx", _xlsx_peek),
}


def extract(data: bytes, *, filename: str, mime: str = "", handling: str = "extract-text") -> ExtractResult:
    """Best-effort text for a dropped file. ``handling='metadata-only'`` short-circuits to no text."""
    if handling != "extract-text":
        return ExtractResult("", "metadata-only")
    ext = Path(filename or "").suffix.lstrip(".").lower()
    entry = _EXTRACTORS.get(ext)
    if entry is None and mime.startswith("text/"):
        entry = ("text", _plain)
    if entry is None:
        return ExtractResult("", "metadata-only")
    method, fn = entry
    try:
        return _clip(fn(data), method)
    except Exception:                                  # missing parser / corrupt file -> degrade
        return ExtractResult("", "metadata-only", meta={"extract_error": True})
