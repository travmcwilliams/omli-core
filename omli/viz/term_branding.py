"""OMLi branding for the embedded `claude` terminal.

Claude Code paints its startup banner into the alt-screen with ABSOLUTE cursor
positioning: the pixel-Claude logo is three literal block-glyph runs, and every text
token (version / model / cwd) is placed by absolute column (``\\x1b[12G`` ...). Because
the text is positioned absolutely, the logo cells are visually independent of it — so we
can swap the logo glyph-runs for an equal-width OMLi wordmark and the "Claude Code
vX / Opus 4.8 · Claude Max / <cwd>" text stays exactly where it is.

Design contract:

* **Width-exact.** Each replacement occupies the same number of display cells as the run
  it replaces, so the cursor ends on the same column and the absolute-positioned text
  still lands correctly. (We do NOT relabel the product text — keeping "Claude Code
  vX" visible is honest provenance; we brand the surface, not masquerade.)
* **Stateless run-matching.** We match the literal glyph runs wherever they appear, so a
  mid-session repaint (resize / clear) is rebranded too.
* **Fail-open.** Anything we don't recognise passes through byte-for-byte. If branding is
  disabled the factory returns ``None`` and the pump does zero work.
* **Chunk-split-safe.** A run straddling two PTY reads is held in a small carry buffer
  and matched once the rest arrives; ``flush()`` drains the carry at EOF.

Config is data (``packs/term_branding.yaml``); env ``OMLI_TERM_BRAND`` (1/0/true/false)
overrides the pack's ``enabled`` flag. Default off.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import yaml

_OMLI_ROOT = Path(__file__).resolve().parents[2]
_CFG_PATH = _OMLI_ROOT / "packs" / "term_branding.yaml"

# The pixel-Claude sprite, exactly as Claude Code emits it (block elements). Widths are
# the display-cell counts we must preserve.
_LOGO_TOP = "▐▛███▜▌"          # ▐▛███▜▌  (7 cells)
_LOGO_MID = "▝▜█████▛▘"  # ▝▜█████▛▘ (9)
_LOGO_FOOT_L = "▘▘"                                     # ▘▘        (2)
_LOGO_FOOT_R = "▝▝"                                     # ▝▝        (2)


def _load_cfg() -> dict:
    if _CFG_PATH.exists():
        try:
            return yaml.safe_load(_CFG_PATH.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}
    return {}


def _enabled(cfg: dict) -> bool:
    env = os.environ.get("OMLI_TERM_BRAND")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes", "on")
    return bool(cfg.get("enabled", False))


def _paint(text: str, width: int, color: tuple[int, int, int]) -> str:
    """A replacement string that occupies exactly ``width`` display cells.

    ``text`` (clipped to ``width``) is rendered bold in truecolor, right-padded with plain
    spaces so the total visible width is exact. Empty text yields plain spaces (no SGR)."""
    text = text[:width]
    pad = " " * (width - len(text))
    if not text:
        return " " * width
    r, g, b = color
    return f"\x1b[1;38;2;{r};{g};{b}m{text}\x1b[39;22m{pad}"


class BrandFilter:
    """Streaming rewrite of the Claude logo glyph-runs into an OMLi wordmark.

    ``feed(chunk)`` returns the rewritten chunk (possibly holding back a few trailing
    chars that might begin a run in the next chunk); ``flush()`` returns any held tail.
    """

    def __init__(self, wordmark: str = "OMLi", color: tuple[int, int, int] = (120, 170, 255)) -> None:
        # Ordered longest-first so a short run can never shadow a longer one at the same spot.
        self._subs: list[tuple[str, str]] = [
            (_LOGO_MID, _paint("", len(_LOGO_MID), color)),          # widest row → blank
            (_LOGO_TOP, _paint(wordmark, len(_LOGO_TOP), color)),    # top row → wordmark
            (_LOGO_FOOT_L, " " * len(_LOGO_FOOT_L)),
            (_LOGO_FOOT_R, " " * len(_LOGO_FOOT_R)),
        ]
        self._subs.sort(key=lambda kv: len(kv[0]), reverse=True)
        self._maxlen = max(len(k) for k, _ in self._subs)
        self._buf = ""

    def _match_at(self, s: str, i: int) -> Optional[tuple[str, str]]:
        for pat, rep in self._subs:  # already longest-first
            if s.startswith(pat, i):
                return pat, rep
        return None

    def _could_start_run(self, tail: str) -> bool:
        """True if ``tail`` is a strict prefix of some run (so it might complete later)."""
        return any(pat.startswith(tail) and len(tail) < len(pat) for pat, _ in self._subs)

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        s = self._buf
        n = len(s)
        out: list[str] = []
        i = 0
        while i < n:
            m = self._match_at(s, i)
            if m is not None:
                out.append(m[1])
                i += len(m[0])
                continue
            # Only hold back a tail that could still grow into a run; otherwise emit.
            if n - i < self._maxlen and self._could_start_run(s[i:]):
                break
            out.append(s[i])
            i += 1
        self._buf = s[i:]
        return "".join(out)

    def flush(self) -> str:
        tail, self._buf = self._buf, ""
        return tail


def make_brand_filter() -> Optional[BrandFilter]:
    """Return a configured :class:`BrandFilter`, or ``None`` when branding is disabled."""
    cfg = _load_cfg()
    if not _enabled(cfg):
        return None
    wordmark = str(cfg.get("wordmark", "OMLi"))
    raw = cfg.get("color", [120, 170, 255])
    try:
        color = (int(raw[0]), int(raw[1]), int(raw[2]))
    except Exception:
        color = (120, 170, 255)
    return BrandFilter(wordmark=wordmark, color=color)
