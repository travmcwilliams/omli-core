"""Opt-in internet search for the Brain Cockpit — stdlib-only, fail-soft.

The brain chat is grounded in OMLi's own corpus by default (local-first). When the
user explicitly opts in — the 🌐 toggle on the cockpit, or a message that literally
asks to search the web — one deterministic search runs BEFORE any model call and its
results are handed to both the llama draft and Claude as extra, clearly-labelled
context. The search itself is not a model and makes no decisions (Primitive 2: the
deterministic step wraps the LLM, never the other way around).

Backend: DuckDuckGo's plain-HTML endpoint (`html.duckduckgo.com/html/`) fetched with
`urllib` and parsed with the stdlib `HTMLParser` — no API key, no new dependency.
Everything fails soft: an unreachable network yields `[]` and the turn proceeds on
local context alone, so the pipeline stays offline-safe. The `Search` seam is
injectable, so tests never touch the network.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable

# A `Search` maps a query to result dicts [{title, url, snippet}]; tests inject a stub.
Search = Callable[[str], list[dict[str, Any]]]

_ENDPOINT = "https://html.duckduckgo.com/html/"
# A plain browser UA: DDG answers custom/bot-ish UAs (and bare GETs) with an HTTP 202
# challenge page instead of results, so we present as a browser and POST the form.
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_DEFAULT_K = 5
_TIMEOUT = 10
_MAX_SNIPPET = 300

# Explicit, literal web-intent phrases. Deliberately conservative: this gate only
# fires when the user *asks* for the internet, never on topical guesses.
_WEB_PHRASES = (
    "search the web",
    "search the internet",
    "search online",
    "look up online",
    "look online",
    "check the web",
    "check online",
    "on the internet",
    "google for",
    "google it",
    "web search",
)


def wants_web_search(message: str) -> bool:
    """Deterministic pre-gate: does the message explicitly ask for an internet search?"""
    lower = " ".join((message or "").lower().split())
    return any(phrase in lower for phrase in _WEB_PHRASES)


# --- DuckDuckGo HTML parsing (pure — testable offline) -----------------------

class _DDGParser(HTMLParser):
    """Collect result__a anchors (title + href) and result__snippet text."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, Any]] = []
        self._in_title = False
        self._in_snippet = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        cls = dict(attrs).get("class") or ""
        if tag == "a" and "result__a" in cls:
            href = dict(attrs).get("href") or ""
            self.results.append({"title": "", "url": _clean_url(href), "snippet": ""})
            self._in_title = True
        elif "result__snippet" in cls:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if self._in_title and tag == "a":
            self._in_title = False
        elif self._in_snippet and tag in ("a", "td", "div", "span"):
            self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if not self.results:
            return
        if self._in_title:
            self.results[-1]["title"] += data
        elif self._in_snippet:
            self.results[-1]["snippet"] += data


def _clean_url(href: str) -> str:
    """Resolve DuckDuckGo's redirect wrapper (`/l/?uddg=<real url>`) to the real URL."""
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if parsed.path.startswith("/l/"):
        uddg = urllib.parse.parse_qs(parsed.query).get("uddg")
        if uddg:
            return uddg[0]
    return href


def parse_ddg_html(html: str, k: int = _DEFAULT_K) -> list[dict[str, Any]]:
    """Parse the DDG html-endpoint markup into [{title, url, snippet}]. Pure."""
    parser = _DDGParser()
    try:
        parser.feed(html or "")
    except Exception:
        pass
    out = []
    for r in parser.results:
        title = " ".join(unescape(r["title"]).split())
        snippet = " ".join(unescape(r["snippet"]).split())[:_MAX_SNIPPET]
        if title and r["url"]:
            out.append({"title": title, "url": r["url"], "snippet": snippet})
        if len(out) >= k:
            break
    return out


# --- the live search ---------------------------------------------------------

def ddg_search(query: str, k: int = _DEFAULT_K, timeout: int = _TIMEOUT) -> list[dict[str, Any]]:
    """Search DuckDuckGo; return up to `k` results. Never raises — [] on any failure."""
    query = (query or "").strip()
    if not query:
        return []
    data = urllib.parse.urlencode({"q": query}).encode("utf-8")
    req = urllib.request.Request(_ENDPOINT, data=data, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    return parse_ddg_html(html, k=k)


def render_web_context(results: list[dict[str, Any]]) -> str:
    """Format search results as a prompt block ('' when there are none)."""
    lines = []
    for r in results or []:
        title = str(r.get("title", "")).strip()
        url = str(r.get("url", "")).strip()
        snippet = str(r.get("snippet", "")).strip()
        if title and url:
            lines.append(f"- {title} ({url}): {snippet}" if snippet
                         else f"- {title} ({url})")
    return "\n".join(lines)
