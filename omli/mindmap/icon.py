"""Node icons for the mind-map: a Tabler icon by keyword, else a procedural seed.

Two tiers, both pure and deterministic — no model, no network, no directory scan:

  * ``keyword_icon`` matches a node's text against a concept→icon map (DATA, in
    ``packs/mindmap_icons.yaml`` — AIMLi Primitive 1: the core names no concepts)
    and returns a real vendored **Tabler** icon name when a concept is recognized
    ("database", "shield-lock", …).
  * when nothing matches, ``icon_for`` falls back to a **procedural seed** (hue,
    form, arms, …) the canvas renders as a generative SVG — the original behavior,
    so every node still gets a stable, unique icon.

The same text always yields the same icon, reproducible and unit-testable without
a browser or the (on-demand, gitignored) Tabler bundle on disk.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Callable

import yaml

# Generative forms the canvas knows how to draw from a seed.
FORMS: tuple[str, ...] = ("orbit", "petal", "sigil", "lattice", "burst")

# A few legible category glyphs overlaid on the procedural seed (kept for the
# fallback path; a matched Tabler icon carries its own meaning and needs none).
GLYPH_HINTS: dict[str, str] = {
    "data": "▦", "question": "?", "risk": "△", "goal": "◎", "task": "▶",
    "idea": "✦", "note": "✎", "model": "◍", "user": "☺", "system": "⚙",
    "metric": "∿", "decision": "⌥", "source": "⛁", "concept": "✶",
}

# Keyword→icon rules live in a pack (data, not code). Resolved relative to the hub
# so it works from any CWD; degrades to an empty rule set (⇒ all procedural) if absent.
_RULES_PATH = Path(__file__).resolve().parents[2] / "packs" / "mindmap_icons.yaml"
_TABLER_BASE = "/assets/icons/tabler/"
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_RULES_CACHE: list[dict[str, Any]] | None = None


def load_icon_rules(path: Path | None = None) -> list[dict[str, Any]]:
    """Load ``[{icon, keywords}]`` from the pack. Cached; returns ``[]`` if unreadable."""
    global _RULES_CACHE
    if path is None and _RULES_CACHE is not None:
        return _RULES_CACHE
    p = path or _RULES_PATH
    rules: list[dict[str, Any]] = []
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        for r in data.get("rules", []):
            icon = str(r.get("icon", "")).strip()
            kws = [str(k).strip().lower() for k in r.get("keywords", []) if str(k).strip()]
            if icon and kws:
                rules.append({"icon": icon, "keywords": kws})
    except Exception:
        rules = []
    if path is None:
        _RULES_CACHE = rules
    return rules


def keyword_icon(text: str, rules: list[dict[str, Any]] | None = None) -> str | None:
    """First rule whose keyword matches ``text`` wins → its Tabler icon name, else None.

    Single-word keywords match a whole-word token (so "sql" hits "run sql" but not
    "mysql"); a keyword containing a space or hyphen matches as a substring.
    """
    rules = rules if rules is not None else load_icon_rules()
    low = " ".join((text or "").lower().split())
    toks = set(_TOKEN_RE.findall(low))
    for rule in rules:
        for kw in rule["keywords"]:
            hit = (kw in low) if (" " in kw or "-" in kw) else (kw in toks)
            if hit:
                return str(rule["icon"])
    return None


def _digest(text: str, glyph: str = "") -> bytes:
    norm = " ".join((text or "").lower().split())
    return hashlib.sha256((glyph + "::" + norm).encode("utf-8")).digest()


def procedural_seed(text: str, glyph: str = "") -> dict[str, Any]:
    """Deterministic generative-SVG seed for ``text`` — the fallback when no keyword hits.

    Byte i of the SHA-256 digest drives each visual parameter, so unrelated ideas
    diverge while identical text re-derives an identical icon.
    """
    d = _digest(text, glyph)
    hue = d[0] * 360 // 256
    hue2 = (hue + 90 + (d[1] % 120)) % 360          # accent, offset from base
    form = FORMS[d[2] % len(FORMS)]
    arms = 3 + (d[3] % 6)                            # 3..8 spokes/petals/cells
    rings = 1 + (d[4] % 3)                           # 1..3 concentric layers
    rotation = d[5] * 360 // 256                     # base rotation in degrees
    jitter = d[6] / 255.0                            # 0..1 organic wobble
    sat = 58 + (d[7] % 22)                           # 58..79 %
    light = 52 + (d[8] % 16)                         # 52..67 %
    return {
        "kind": "procedural",
        "seed": int.from_bytes(d[:4], "big"),
        "form": form,
        "hue": hue,
        "hue2": hue2,
        "sat": sat,
        "light": light,
        "arms": arms,
        "rings": rings,
        "rotation": rotation,
        "jitter": round(jitter, 3),
        "glyph": GLYPH_HINTS.get((glyph or "").lower().strip(), glyph[:1] if glyph else ""),
    }


def _tabler_dict(name: str, text: str, glyph: str) -> dict[str, Any]:
    """The discriminated tabler result, with a deterministic per-node tint (same
    digest-driven aesthetic as the procedural seed)."""
    d = _digest(text, glyph)
    return {
        "kind": "tabler",
        "name": name,
        "src": _TABLER_BASE + name + ".svg",
        "hue": d[0] * 360 // 256,
        "sat": 58 + (d[7] % 22),
        "light": 56 + (d[8] % 14),
        "glyph": GLYPH_HINTS.get((glyph or "").lower().strip(), ""),
    }


def icon_for(text: str, glyph: str = "", *,
             rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Pick a node icon: a keyword-matched Tabler icon, else a procedural seed.

    The pure, offline path (no model). For the optional LLM boost see
    ``icon_for_text``. Returns a discriminated dict the canvas can render either way:
      * ``{"kind": "tabler", "name", "src", "hue", ...}`` — a real library icon
      * ``{"kind": "procedural", ...seed}``               — the generative fallback
    """
    name = keyword_icon(text, rules)
    return _tabler_dict(name, text, glyph) if name else procedural_seed(text, glyph)


# --- optional LLM boost: suggest a Tabler icon when no keyword matched -------
# Deterministic gates sandwich the model (AIMLi Primitive 2): the keyword tier is
# the PRE-filter (the LLM runs only when it returns nothing), and every suggestion
# is POST-validated against the real vendored icon set — a hallucinated name is
# rejected and the node falls back to the procedural seed. The model is thus never
# the first or last decision-maker.

# A bounded shortlist keeps the prompt small; the post-gate (name ∈ vendored set)
# is the real guarantee, so this list is a hint, not a contract. All names verified.
_BOOST_SHORTLIST: tuple[str, ...] = (
    "database", "shield-lock", "shield", "lock", "scale", "brain", "robot", "rocket",
    "bug", "chart-bar", "chart-line", "chart-pie", "git-branch", "world", "network",
    "file-text", "mail", "messages", "message", "users", "user", "settings", "bulb",
    "checklist", "clipboard", "cloud", "server", "cpu", "coin", "wallet", "credit-card",
    "flask", "bolt", "clock", "calendar", "map", "compass", "alert-triangle", "target",
    "search", "filter", "puzzle", "package", "box", "folder", "check", "key", "flag",
    "tag", "link", "download", "upload", "trash", "edit", "pencil", "eye", "bell", "code",
    "terminal", "activity", "trending-up", "heart", "star", "home", "book", "bookmark",
    "camera", "phone", "building", "award", "gift", "truck", "shopping-cart",
    "device-desktop", "plug", "ruler",
)

_BOOST_PROMPT = (
    "Choose the single icon that best represents this short label for a mind-map node.\n"
    "Reply with ONLY one name from the list below, exactly as written, or the word none.\n\n"
    "Label: {text}\n\nIcons: {icons}\n"
)

_NAME_RE = re.compile(r"[a-z][a-z0-9-]+")


def _extract_name(raw: str) -> str | None:
    """First kebab/lowercase token from the model reply; None for empty or 'none'."""
    for tok in _NAME_RE.findall((raw or "").lower()):
        return None if tok == "none" else tok
    return None


def suggest_tabler_icon(
    text: str,
    *,
    names: set[str] | frozenset[str],
    generate: Callable[[str], str],
    shortlist: tuple[str, ...] = _BOOST_SHORTLIST,
    min_len: int = 3,
) -> str | None:
    """Gated LLM icon suggestion — a validated Tabler name, or None.

    PRE-gate: runs only for substantial text (deterministic length check). Calls
    ``generate`` (a ``str -> str`` model fn — injected, so this is unit-testable
    offline) with a bounded shortlist. POST-gate: the reply must name a real
    vendored icon (``in names``); a hallucination, "none", or an error → None, and
    the caller keeps the procedural seed.
    """
    t = " ".join((text or "").split())
    if len(t) < min_len:
        return None
    prompt = _BOOST_PROMPT.format(text=t[:200], icons=", ".join(shortlist))
    try:
        raw = generate(prompt)
    except Exception:
        return None
    cand = _extract_name(raw)
    return cand if (cand and cand in names) else None


def icon_for_text(
    text: str,
    glyph: str = "",
    *,
    rules: list[dict[str, Any]] | None = None,
    names: set[str] | frozenset[str] | None = None,
    generate: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """``icon_for`` + optional gated LLM boost.

    Keyword tier first; if it misses AND both ``names`` (the real vendored set) and
    a ``generate`` fn are supplied, try a gated LLM suggestion; else the procedural
    seed. Omit ``names``/``generate`` to get the pure deterministic behavior.
    """
    kw = keyword_icon(text, rules)
    if kw:
        return _tabler_dict(kw, text, glyph)
    if names is not None and generate is not None:
        name = suggest_tabler_icon(text, names=names, generate=generate)
        if name:
            return _tabler_dict(name, text, glyph)
    return procedural_seed(text, glyph)
