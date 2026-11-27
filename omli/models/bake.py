"""Bake a derived Ollama model that carries OMLi + project context in its identity.

There is no GPU fine-tune in this repo. What we *can* do, cheaply and locally, is
"bake" a derived Ollama tag: ``FROM llama3.1:8b`` plus a ``SYSTEM`` prompt that distills
who OMLi is and a compact digest of the ingested projects. The result is a real, named
model artifact — ``omli-llama:<stamp>`` — that Ollama serves like any other, so the Brain
Cockpit can auto-select "the most recently trained llama" and get answers grounded in the
hub's own world rather than an off-the-shelf model's.

This is a *context bake*, not weight training: it is fast, deterministic given the same
corpus, and re-runnable whenever the projects change. A true LoRA fine-tune (real weight
change) is a later, GPU-gated step; this gives us the "latest built llama" tag today.

Pure/stdlib only. The Ollama HTTP query and the `ollama create` subprocess are both
injectable so the module tests fully offline.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Optional

_REPO = Path(__file__).resolve().parents[2]
_STORE = _REPO / "var" / "artifacts.jsonl"
_BASE_MODEL = "llama3.1:8b"
_TAG_PREFIX = "omli-llama"
_FALLBACK = _BASE_MODEL

# A `ListFn` returns the parsed Ollama /api/tags payload (``{"models": [...]}``).
ListFn = Callable[[], dict]
# A `RunFn` runs an argv list and returns (returncode, stdout, stderr).
RunFn = Callable[[list[str]], tuple[int, str, str]]


# --- selecting the newest baked tag ----------------------------------------

def _default_list(host: str = "http://localhost:11434") -> dict:
    req = urllib.request.Request(f"{host.rstrip('/')}/api/tags", method="GET")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def latest_baked_tag(list_fn: Optional[ListFn] = None) -> Optional[str]:
    """Newest ``omli-llama:*`` tag by modified time, or None if none exist/reachable."""
    lister = list_fn or _default_list
    try:
        payload = lister()
    except Exception:
        return None
    baked = [m for m in (payload.get("models") or [])
             if str(m.get("name", "")).startswith(_TAG_PREFIX + ":")]
    if not baked:
        return None
    baked.sort(key=lambda m: str(m.get("modified_at", "")), reverse=True)
    return str(baked[0]["name"])


def select_model(list_fn: Optional[ListFn] = None) -> str:
    """The model the cockpit should talk to: newest baked tag, else the base llama."""
    return latest_baked_tag(list_fn) or _FALLBACK


# --- distilling the corpus into a SYSTEM prompt ----------------------------

def distill_digest(store_path: Path = _STORE, *, max_projects: int = 12,
                   readme_chars: int = 220) -> str:
    """A compact, bounded digest of ingested projects for the SYSTEM prompt.

    Reads the artifact log line-by-line and defensively — a partial, legacy, or slightly
    malformed record must never crash a bake, so we only need ``kind`` + ``payload`` here
    rather than the full ``ArtifactStore`` schema.
    """
    if not store_path.exists():
        return "(no ingested projects yet)"
    lines: list[str] = []
    seen: set[str] = set()
    for raw in store_path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("kind") != "CanonicalInput":
            continue
        payload = rec.get("payload") or {}
        pid = str(payload.get("project") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        langs = ", ".join(payload.get("languages") or []) or "unknown"
        entry = f"- {pid} [{langs}]"
        readme = str(payload.get("readme") or "").strip()
        if readme:
            entry += ": " + " ".join(readme.split())[:readme_chars]
        lines.append(entry)
        if len(lines) >= max_projects:
            break
    return "\n".join(lines) if lines else "(no ingested projects yet)"


def build_system_prompt(digest: str) -> str:
    return (
        "You are OMLi's local model — the resident llama of the OMLi hub, a local-first "
        "AI platform that ingests a portfolio of software projects and reasons over them. "
        "You are grounded, concrete, and honest: when you do not know, you say so plainly "
        "rather than inventing detail. You answer in the context of these projects:\n\n"
        f"{digest}\n\n"
        "When asked about the hub or a project, ground your answer in this context and in "
        "any retrieved snippets you are given. Be concise unless asked to expand."
    )


def build_modelfile(system: str, base: str = _BASE_MODEL) -> str:
    """A Modelfile string: base model + baked SYSTEM identity + steady params."""
    # Triple-quote the SYSTEM so newlines in the digest are preserved by Ollama.
    return (
        f"FROM {base}\n"
        "PARAMETER temperature 0.3\n"
        "PARAMETER num_ctx 8192\n"
        f'SYSTEM """{system}"""\n'
    )


# --- baking ----------------------------------------------------------------

def _default_run(argv: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def bake(tag: str, *, store_path: Path = _STORE, base: str = _BASE_MODEL,
         run_fn: Optional[RunFn] = None) -> dict:
    """Build the Modelfile and run ``ollama create <tag>``. Returns a result dict.

    Shape: {"ok": bool, "tag": str, "modelfile": str, "output": str}.
    """
    digest = distill_digest(store_path)
    modelfile = build_modelfile(build_system_prompt(digest), base=base)
    runner = run_fn or _default_run
    fd, mpath = tempfile.mkstemp(prefix="omli_modelfile_", suffix=".txt")
    try:
        Path(mpath).write_text(modelfile, encoding="utf-8")
        try:
            code, out, err = runner(["ollama", "create", tag, "-f", mpath])
        except FileNotFoundError:
            return {"ok": False, "tag": tag, "modelfile": modelfile,
                    "output": "ollama CLI not found on PATH"}
        except Exception as exc:  # pragma: no cover - defensive
            return {"ok": False, "tag": tag, "modelfile": modelfile,
                    "output": f"failed to run ollama create: {exc}"}
    finally:
        try:
            Path(mpath).unlink()
        except OSError:
            pass
    ok = code == 0
    return {"ok": ok, "tag": tag, "modelfile": modelfile,
            "output": (out or err).strip()[:4000]}


def default_tag(stamp: str) -> str:
    """Compose a safe ``omli-llama:<stamp>`` tag from a caller-supplied timestamp.

    Time is injected (never read here) so the module stays deterministic and testable.
    """
    safe = "".join(c for c in stamp if c.isalnum() or c in "-_.") or "latest"
    return f"{_TAG_PREFIX}:{safe[:40]}"


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    from datetime import datetime, timezone

    p = argparse.ArgumentParser(
        prog="omli.models.bake",
        description="bake a derived Ollama tag carrying OMLi + project context")
    p.add_argument("--tag", default=None,
                   help="tag to create (default: omli-llama:<UTC stamp>)")
    p.add_argument("--base", default=_BASE_MODEL, help="base Ollama model")
    p.add_argument("--dry-run", action="store_true",
                   help="print the Modelfile without calling `ollama create`")
    args = p.parse_args(argv)

    tag = args.tag or default_tag(datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    if args.dry_run:
        digest = distill_digest()
        print(build_modelfile(build_system_prompt(digest), base=args.base))
        print(f"\n(dry run — would create tag: {tag})")
        return 0
    result = bake(tag, base=args.base)
    print(result["output"] or ("created " + tag if result["ok"] else "failed"))
    print(f"tag: {result['tag']}  ok: {result['ok']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
