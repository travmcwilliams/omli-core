"""Enumerate a project's components for the mind-map palette (offline, no model).

Pick a project (from ``packs/projects.yaml``) and this walks its source tree to
produce a categorized, capped list of draggable palette items:

    data       — the project (and its top-level dirs) as RAG source corpora
    package    — Python packages (dirs with __init__.py)
    module     — the meatiest source files
    entrypoint — __main__.py / files with a `__main__` guard / [project.scripts]
    docs       — README section headings

Each item carries a procedural ``icon`` seed (``icon_for``) and a short
``description`` pulled from the real docstring / README heading — deterministic
and model-free, so the palette fills instantly and offline. Reuses the walk
constants and helpers already proven in ``omli.viz.codereader`` /
``omli.ingest.scanner`` rather than declaring its own.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Optional

from omli.mindmap.icon import icon_for
from omli.viz.codereader import _CODE_EXT, _SKIP_DIRS

_REPO = Path(__file__).resolve().parents[2]
_MAX_FILE_BYTES = 200_000
# For DATA sources we exclude only VCS/build junk — codereader._SKIP_DIRS drops
# `data`/`var`/`logs`/`outputs`, but those are exactly the corpora we want to offer.
_DATA_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
              ".mypy_cache", ".idea", ".ruff_cache", "dist", "build", ".next",
              ".gradle", ".tox", ".eggs", "site-packages"}
_ENTRY_NAMES = {"__main__.py", "main.py", "cli.py", "app.py", "run.py", "manage.py"}
_README_NAMES = ("README.md", "README.rst", "README.txt", "README")

# per-category caps so high-level items are never crowded out by many modules
_CAP_DATA, _CAP_PKG, _CAP_ENTRY, _CAP_DOCS = 8, 10, 8, 8

# category -> the icon glyph that colors its procedural icon
_GLYPH = {"data": "source", "package": "system", "module": "concept",
          "entrypoint": "task", "docs": "note"}
_CATEGORIES = [
    {"id": "data", "label": "Data sources"},
    {"id": "package", "label": "Packages"},
    {"id": "module", "label": "Modules"},
    {"id": "entrypoint", "label": "Entrypoints"},
    {"id": "docs", "label": "Docs"},
]


def _resolve_project(project: str, root: Optional[Path]) -> Optional[tuple[str, Path]]:
    """(name, path) for a registry project name, or a raw path if it exists."""
    root = root or _REPO
    try:
        from omli.ingest.registry import load_project_registry
        reg = load_project_registry(root / "packs" / "projects.yaml")
        for e in reg.entries:
            if e.name == project:
                return e.name, Path(e.path)
    except Exception:
        pass
    p = Path(project)
    if p.exists():
        return p.name, p
    return None


def _slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return (s or "c")[:60]


def _first_sentence(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    # cut at the first sentence end, else hard-truncate
    m = re.search(r"(.+?[.!?])(\s|$)", text)
    out = m.group(1) if m and len(m.group(1)) <= limit else text
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def _py_docstring(text: str) -> str:
    """Module docstring via ast; fall back to a leading triple-quoted block."""
    try:
        doc = ast.get_docstring(ast.parse(text))
        if doc:
            return _first_sentence(doc)
    except Exception:
        pass
    m = re.search(r'^\s*(?:[rubRUB]{0,2})("""|\'\'\')(.*?)\1', text, re.S)
    return _first_sentence(m.group(2)) if m else ""


def _other_docstring(text: str) -> str:
    """First comment/JSDoc-ish line for non-Python files."""
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        s = s.lstrip("/#*-;").strip()
        if s and not s.startswith(("import", "from", "package", "use ", "'use")):
            return _first_sentence(s)
    return ""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _item(name: str, rel: str, path: str, kind: str, category: str,
          description: str, extra_meta: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    glyph = _GLYPH.get(category, "concept")
    it: dict[str, Any] = {
        "id": _slug(rel or name),
        "name": name,
        "rel": rel,
        "path": path,
        "kind": kind,           # the MindNode kind a drop creates: "source" | "component"
        "category": category,
        "glyph": glyph,
        "description": description,
        "icon": icon_for(name, glyph),
    }
    if extra_meta:
        it["meta"] = extra_meta
    return it


def list_components(project: str, *, root: Optional[Path] = None,
                    cap: int = 40) -> dict[str, Any]:
    """Return the categorized component palette for ``project``.

    Shape: {"ok", "project", "path", "categories":[...], "components":[...]}.
    Never raises — an unknown project or unreadable tree yields an empty list.
    """
    resolved = _resolve_project(project, root)
    if resolved is None:
        return {"ok": False, "error": f"unknown project: {project}",
                "project": project, "categories": _CATEGORIES, "components": []}
    name, base = resolved
    if not base.exists():
        return {"ok": False, "error": f"path does not exist: {base}",
                "project": name, "path": str(base), "categories": _CATEGORIES,
                "components": []}

    data: list[dict[str, Any]] = []
    packages: list[dict[str, Any]] = []
    entrypoints: list[dict[str, Any]] = []
    code_files: list[tuple[int, Path]] = []   # (size, path) for module ranking

    # --- data sources: the project root + its top-level dirs -----------------
    data.append(_item(name, "", str(base), "source", "data",
                      f"The whole {name} project as a retrieval corpus.",
                      {"catalog_ref": {"name": name, "path": str(base)}}))
    try:
        for child in sorted(base.iterdir(), key=lambda c: c.name.lower()):
            if not child.is_dir() or child.name in _DATA_SKIP or child.name.startswith("."):
                continue
            if len(data) - 1 >= _CAP_DATA:
                break
            data.append(_item(f"{name}/{child.name}", child.name, str(child), "source", "data",
                              f"The {child.name}/ folder as a sub-corpus.",
                              {"catalog_ref": {"name": f"{name}/{child.name}", "path": str(child)}}))
    except OSError:
        pass

    # --- one walk: packages + candidate code files ---------------------------
    import os
    for dp, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        dpath = Path(dp)
        if "__init__.py" in files and len(packages) < _CAP_PKG:
            rel = str(dpath.relative_to(base)) or dpath.name
            desc = _py_docstring(_read(dpath / "__init__.py"))
            packages.append(_item(dpath.name, rel, str(dpath), "component", "package",
                                  desc or f"Python package `{rel}`."))
        for fn in files:
            ext = Path(fn).suffix.lower()
            if ext not in _CODE_EXT:
                continue
            full = dpath / fn
            try:
                size = full.stat().st_size
            except OSError:
                continue
            if size == 0 or size > _MAX_FILE_BYTES:
                continue
            code_files.append((size, full))

    # --- classify code files into entrypoints vs modules ---------------------
    # rank by size (meatiest first) so the palette shows substantive files
    code_files.sort(key=lambda sp: -sp[0])
    modules: list[dict[str, Any]] = []
    module_budget = max(1, cap - len(data) - len(packages) - _CAP_ENTRY - _CAP_DOCS)
    for _size, full in code_files:
        rel = str(full.relative_to(base))
        text = _read(full)
        is_py = full.suffix.lower() == ".py"
        desc = _py_docstring(text) if is_py else _other_docstring(text)
        is_entry = (full.name in _ENTRY_NAMES
                    or (is_py and re.search(r'if\s+__name__\s*==\s*[\'"]__main__[\'"]', text)))
        if is_entry and len(entrypoints) < _CAP_ENTRY:
            entrypoints.append(_item(full.name, rel, str(full), "component", "entrypoint",
                                     desc or f"Entry point `{rel}`."))
        elif len(modules) < module_budget:
            modules.append(_item(full.stem, rel, str(full), "component", "module",
                                 desc or f"Source module `{rel}`."))

    # --- [project.scripts] entrypoints from pyproject ------------------------
    for scr in _pyproject_scripts(base):
        if len(entrypoints) >= _CAP_ENTRY:
            break
        entrypoints.append(_item(scr, f"script:{scr}", str(base / "pyproject.toml"),
                                 "component", "entrypoint", f"Console script `{scr}`."))

    # --- docs: README section headings ---------------------------------------
    docs: list[dict[str, Any]] = []
    for title in _readme_headings(base):
        if len(docs) >= _CAP_DOCS:
            break
        docs.append(_item(title, f"doc:{title}", str(base), "component", "docs",
                          f"README section: {title}."))

    components = data + packages + entrypoints + modules + docs
    return {"ok": True, "project": name, "path": str(base),
            "categories": _CATEGORIES, "components": components[:cap]}


def _pyproject_scripts(base: Path) -> list[str]:
    pp = base / "pyproject.toml"
    if not pp.is_file():
        return []
    try:
        import tomllib
        data = tomllib.loads(pp.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    scripts = (data.get("project", {}) or {}).get("scripts", {}) or {}
    return list(scripts.keys())


def _readme_headings(base: Path) -> list[str]:
    for nm in _README_NAMES:
        p = base / nm
        if p.is_file():
            text = _read(p)[:8000]
            heads = [ln.lstrip("# ").strip() for ln in text.splitlines()
                     if ln.startswith("#")]
            # drop the top title (usually the project name) and dedupe
            seen: set[str] = set()
            out: list[str] = []
            for h in heads:
                k = h.lower()
                if h and k not in seen:
                    seen.add(k)
                    out.append(h)
            return out[1:] if len(out) > 1 else out
    return []
