"""Project scanner — deterministic, read-only normalization of a path.

Given a project directory, produce a normalized fact sheet AND a bounded slice of real
context — README excerpt, top-level layout, declared dependencies, recent commit subjects,
a code census, and deterministic release/readiness signals (version, entry points, tests,
CI, license, docs, changelog, containerfile) — so downstream assessment reasons over what
the project actually IS, not just its metadata. No LLM and no domain knowledge: generic
markers only. Pure read path.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

try:
    import tomllib  # py3.11+
except Exception:  # pragma: no cover
    tomllib = None  # type: ignore

# Generic manifest -> language inference. Plain build-tooling facts, no vertical names.
_MANIFEST_LANGUAGE = {
    "pyproject.toml": "python", "requirements.txt": "python", "setup.py": "python",
    "setup.cfg": "python", "Pipfile": "python", "package.json": "javascript",
    "tsconfig.json": "typescript", "Cargo.toml": "rust", "go.mod": "go",
    "pom.xml": "java", "build.gradle": "java", "Gemfile": "ruby", "composer.json": "php",
}

_EXT_LANGUAGE = {
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".jsx": "javascript", ".rs": "rust", ".go": "go", ".java": "java", ".rb": "ruby",
    ".ipynb": "notebook", ".sql": "sql", ".c": "c", ".cpp": "cpp", ".cs": "csharp",
    ".php": "php", ".kt": "kotlin", ".swift": "swift", ".scala": "scala",
}

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
              ".mypy_cache", ".idea", ".ruff_cache", "dist", "build", ".next", "target",
              ".gradle", ".tox", ".cache", "site-packages", ".eggs", "var", "__pypackages__"}

_README_NAMES = ("README.md", "readme.md", "README.rst", "README.txt", "README",
                 "Readme.md", "README.markdown")
_README_MAX = 1800
_LAYOUT_CAP = 40
_DEP_CAP = 30
_WALK_FILE_CAP = 40000


def _mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()


def _readme(root: Path) -> str:
    for name in _README_NAMES:
        p = root / name
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8", errors="replace")[:_README_MAX].strip()
            except OSError:
                return ""
    return ""


def _layout(root: Path) -> list[str]:
    entries: list[str] = []
    try:
        for child in sorted(root.iterdir(), key=lambda c: (c.is_file(), c.name.lower())):
            if child.name in _SKIP_DIRS or child.name.startswith("."):
                continue
            entries.append(child.name + ("/" if child.is_dir() else ""))
            if len(entries) >= _LAYOUT_CAP:
                break
    except OSError:
        pass
    return entries


def _dependencies(root: Path) -> list[str]:
    deps: list[str] = []
    # pyproject.toml (PEP 621 or poetry)
    pp = root / "pyproject.toml"
    if pp.is_file() and tomllib is not None:
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8", errors="replace"))
            for d in (data.get("project", {}) or {}).get("dependencies", []) or []:
                deps.append(str(d).split(";")[0].strip())
            poetry = ((data.get("tool", {}) or {}).get("poetry", {}) or {}).get("dependencies", {}) or {}
            deps.extend(k for k in poetry if k.lower() != "python")
        except Exception:
            pass
    # requirements.txt
    rq = root / "requirements.txt"
    if rq.is_file():
        try:
            for ln in rq.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith(("#", "-")):
                    deps.append(ln)
        except OSError:
            pass
    # package.json
    pj = root / "package.json"
    if pj.is_file():
        try:
            data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
            deps.extend((data.get("dependencies", {}) or {}).keys())
            deps.extend((data.get("devDependencies", {}) or {}).keys())
        except Exception:
            pass
    # normalize: strip version specifiers, dedup, cap
    out: list[str] = []
    seen: set[str] = set()
    for d in deps:
        name = d.split("==")[0].split(">=")[0].split("<=")[0].split("~=")[0].split("[")[0].strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
        if len(out) >= _DEP_CAP:
            break
    return out


def _recent_commits(root: Path, n: int = 6) -> list[str]:
    try:
        r = subprocess.run(["git", "-C", str(root), "log", f"-n{n}", "--pretty=%s"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        if r.returncode != 0:
            return []
        return [s.strip() for s in r.stdout.splitlines() if s.strip()]
    except Exception:
        return []


# Generic release/readiness markers — universal build-tooling facts, no domain names.
_LICENSE_NAMES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "COPYING", "COPYING.md")
_CHANGELOG_NAMES = ("CHANGELOG.md", "CHANGELOG", "CHANGELOG.rst", "CHANGES.md", "HISTORY.md")
_CONTAINER_NAMES = ("Dockerfile", "Containerfile", "docker-compose.yml",
                    "docker-compose.yaml", "compose.yml", "compose.yaml")
_TEST_DIRS = ("tests", "test", "spec", "__tests__")
_DOC_DIRS = ("docs", "doc")
_CI_FILES = (".gitlab-ci.yml", "azure-pipelines.yml", "Jenkinsfile", ".travis.yml",
             ".circleci/config.yml", ".drone.yml", "bitbucket-pipelines.yml")


def _any_exists(root: Path, names: tuple[str, ...]) -> bool:
    return any((root / name).exists() for name in names)


def _has_ci(root: Path) -> bool:
    wf = root / ".github" / "workflows"
    if wf.is_dir():
        try:
            if any(wf.iterdir()):
                return True
        except OSError:
            pass
    return _any_exists(root, _CI_FILES)


def _has_tests(root: Path) -> bool:
    if any((root / d).is_dir() for d in _TEST_DIRS):
        return True
    # top-level test files (test_*.py, *_test.go, *.test.js/.spec.ts, …) without a walk
    try:
        for child in root.iterdir():
            n = child.name.lower()
            if child.is_file() and (n.startswith("test_")
                                    or "_test." in n or ".test." in n or ".spec." in n):
                return True
    except OSError:
        pass
    return False


def _version_and_entry_points(root: Path) -> tuple[str | None, list[str]]:
    """Declared version + named CLI entry points from a manifest (generic, best-effort)."""
    version: str | None = None
    entries: list[str] = []
    pp = root / "pyproject.toml"
    if pp.is_file() and tomllib is not None:
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8", errors="replace"))
            project = data.get("project", {}) or {}
            poetry = ((data.get("tool", {}) or {}).get("poetry", {}) or {})
            version = project.get("version") or poetry.get("version") or version
            for block in (project.get("scripts"), project.get("gui-scripts"),
                          poetry.get("scripts")):
                if isinstance(block, dict):
                    entries.extend(str(k) for k in block)
        except Exception:
            pass
    pj = root / "package.json"
    if pj.is_file():
        try:
            data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
            version = version or (str(data["version"]) if data.get("version") else None)
            binv = data.get("bin")
            if isinstance(binv, dict):
                entries.extend(str(k) for k in binv)
            elif isinstance(binv, str) and data.get("name"):
                entries.append(str(data["name"]))
        except Exception:
            pass
    # dedup, preserve order, bound
    out: list[str] = []
    for e in entries:
        if e and e not in out:
            out.append(e)
    return version, out[:_DEP_CAP]


def _signals(root: Path) -> dict:
    """Deterministic release/readiness signals the work chains reason over (tests, docs,
    versioning, CI, license, packaging) — universal build-tooling facts, never domain data."""
    version, entry_points = _version_and_entry_points(root)
    return {
        "version": version,
        "entry_points": entry_points,
        "has_tests": _has_tests(root),
        "has_ci": _has_ci(root),
        "has_license": _any_exists(root, _LICENSE_NAMES),
        "has_docs": any((root / d).is_dir() for d in _DOC_DIRS),
        "has_changelog": _any_exists(root, _CHANGELOG_NAMES),
        "has_containerfile": _any_exists(root, _CONTAINER_NAMES),
    }


def _empty_signals() -> dict:
    return {"version": None, "entry_points": [], "has_tests": False, "has_ci": False,
            "has_license": False, "has_docs": False, "has_changelog": False,
            "has_containerfile": False}


def _code_census(root: Path) -> dict:
    by_lang: dict[str, int] = {}
    files = 0
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in names:
            lang = _EXT_LANGUAGE.get(os.path.splitext(name)[1].lower())
            if lang:
                by_lang[lang] = by_lang.get(lang, 0) + 1
                files += 1
                if files >= _WALK_FILE_CAP:
                    by_lang = dict(sorted(by_lang.items(), key=lambda kv: -kv[1]))
                    return {"source_files": files, "by_language": by_lang, "capped": True}
    by_lang = dict(sorted(by_lang.items(), key=lambda kv: -kv[1]))
    return {"source_files": files, "by_language": by_lang}


def scan_path(path: str | Path) -> Dict[str, Any]:
    """Normalize one project directory into a JSON-able fact sheet + bounded code context."""
    root = Path(path)
    if not root.exists():
        return {"exists": False, "vcs": None, "manifests": [], "languages": [],
                "marker": "missing", "last_modified": None, "signals": _empty_signals()}

    vcs = "git" if (root / ".git").exists() else None
    manifests = sorted(name for name in _MANIFEST_LANGUAGE if (root / name).exists())

    languages: list[str] = []
    for name in manifests:
        lang = _MANIFEST_LANGUAGE[name]
        if lang not in languages:
            languages.append(lang)
    if not languages:
        try:
            for child in root.iterdir():
                if child.is_file():
                    lang = _EXT_LANGUAGE.get(child.suffix.lower())
                    if lang and lang not in languages:
                        languages.append(lang)
        except OSError:
            pass

    marker = "git" if vcs else ("manifest" if manifests else ("source" if languages else "none"))

    return {
        "exists": True,
        "vcs": vcs,
        "manifests": manifests,
        "languages": sorted(languages),
        "marker": marker,
        "last_modified": _mtime_iso(root),
        # --- enriched real-code context (bounded) ---
        "readme": _readme(root),
        "layout": _layout(root),
        "dependencies": _dependencies(root),
        "recent_commits": _recent_commits(root) if vcs else [],
        "code": _code_census(root),
        # --- release/readiness signals the work chains reason over (P1: generic facts) ---
        "signals": _signals(root),
    }
