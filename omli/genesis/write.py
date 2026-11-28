"""Persist an (approved, possibly edited) genesis bundle into OMLi's real slots.

Writes the hub artifacts under ``context/projects/<id>.*``, seeds the mind-map
store, appends a registry entry to ``packs/projects.yaml``, drops project-side
copies under ``<path>/docs/``, and plants the OMLi self-sync hook. All writes are
keyed off the derived id and the operator-supplied path — never arbitrary input.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from omli.context.composer import context_dir, hub_root, registry_path
from omli.genesis.questions import derive_id
from omli.mindmap.models import MindMap

_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_RECORDED_MARKER = "# --- recorded, not ingested"


@dataclass
class WriteResult:
    id: str
    name: str
    path: str
    files: list[str] = field(default_factory=list)
    registry_added: bool = False
    seeded: bool = False
    ingested: bool = False
    mindmap_id: str = ""

    @property
    def project_page(self) -> str:
        return f"/project?id={self.id}"

    @property
    def mindmap_page(self) -> str:
        return f"/mindmap?id={self.mindmap_id}" if self.mindmap_id else ""

    def to_dict(self) -> dict[str, Any]:
        return {"ok": True, "id": self.id, "name": self.name, "path": self.path,
                "files": self.files, "registry_added": self.registry_added,
                "seeded": self.seeded, "ingested": self.ingested,
                "mindmap_id": self.mindmap_id,
                "project_page": self.project_page, "mindmap_page": self.mindmap_page}


class GenesisError(ValueError):
    """A bundle could not be written (bad id/path, duplicate, or invalid artifact)."""


def project_exists(project_id: str, path: str | None = None, hub: Path | None = None) -> bool:
    """True if the id or path already collides with a registry entry."""
    reg = registry_path(hub or hub_root())
    if not reg.exists():
        return False
    data = yaml.safe_load(reg.read_text(encoding="utf-8")) or {}

    def _norm(p: Any) -> str:
        return str(p).replace("\\", "/").rstrip("/").lower()

    for item in (data.get("projects") or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("name")) == project_id:
            return True
        if path and _norm(item.get("path", "")) == _norm(path):
            return True
    return False


def _append_registry(project_id: str, path: str, hub: Path) -> bool:
    """Append an active entry to packs/projects.yaml, preserving comments/layout."""
    reg = registry_path(hub)
    text = reg.read_text(encoding="utf-8")
    block = f"  - name: {project_id}\n    path: \"{Path(path).as_posix()}\"\n"
    lines = text.splitlines(keepends=True)
    # Insert before the "recorded, not ingested" section so active entries stay grouped.
    # newline="" keeps existing line endings intact (no LF->CRLF rewrite of the file).
    for i, ln in enumerate(lines):
        if _RECORDED_MARKER in ln:
            lines.insert(i, block + "\n")
            reg.write_text("".join(lines), encoding="utf-8", newline="")
            return True
    reg.write_text(text.rstrip("\n") + "\n" + block, encoding="utf-8", newline="")
    return True


def _append_topology(meta: dict[str, Any], hub: Path) -> bool:
    """Add a platforms entry to packs/topology.yaml so the floor shows the right
    icon/label/role for the new project. Idempotent + LF-preserving."""
    pid = str(meta.get("id", ""))
    if not _SAFE_ID.match(pid):
        return False
    label = str(meta.get("label") or meta.get("name") or pid).replace('"', "'")
    icon = str(meta.get("icon") or "📦")
    role = str(meta.get("role") or "product")
    block = f"  {pid}:\n    label: \"{label}\"\n    icon: \"{icon}\"\n    role: {role}\n"
    topo = hub / "packs" / "topology.yaml"
    if not topo.exists():
        topo.write_text("platforms:\n" + block, encoding="utf-8", newline="")
        return True
    text = topo.read_text(encoding="utf-8")
    if re.search(rf"(?m)^  {re.escape(pid)}:\s*$", text):
        return False  # already present
    lines = text.splitlines(keepends=True)
    for i, ln in enumerate(lines):
        if re.match(r"(?m)^platforms:\s*$", ln):
            lines.insert(i + 1, block)
            topo.write_text("".join(lines), encoding="utf-8", newline="")
            return True
    topo.write_text(text.rstrip("\n") + "\n\nplatforms:\n" + block, encoding="utf-8", newline="")
    return True


def _ingest_project(project_id: str, path: str, hub: Path) -> bool:
    """Add the new project to the ingest store so it becomes a 'family'.

    This is what makes it resolve on the project page and appear on the floor —
    those views read the ingest store (var/artifacts.jsonl), not the registry.
    Best-effort and idempotent (the store skips already-seen source refs).
    """
    from omli.artifacts import ArtifactStore
    from omli.ingest.ingestor import Ingestor
    from omli.ingest.registry import ProjectEntry
    try:
        store = ArtifactStore.from_log(hub / "var" / "artifacts.jsonl")
        Ingestor(store).ingest_entry(ProjectEntry(name=project_id, path=path))
        return True
    except Exception:
        return False


def _seed_project(project_id: str, path: Path, hub: Path) -> bool:
    """Sync context in + plant the self-sync hook. Best-effort; never fatal."""
    from omli.context.sync import init_entry, sync_entry
    from omli.ingest.registry import ProjectEntry
    try:
        entry = ProjectEntry(name=project_id, path=str(path))
        sync_entry(entry, hub)
        init_entry(entry, hub)
        return True
    except Exception:
        return False


def write_bundle(payload: dict[str, Any], hub: Path | None = None) -> WriteResult:
    """Write the edited bundle payload (the page's review form) into the hub + project."""
    hub = hub or hub_root()
    meta = payload.get("meta") or {}
    project_id = derive_id(str(meta.get("id") or meta.get("name") or ""))
    if not _SAFE_ID.match(project_id):
        raise GenesisError(f"invalid project id {project_id!r}")
    path_str = str(meta.get("path") or "").strip()
    if not path_str:
        raise GenesisError("a project path is required to create the project")
    if project_exists(project_id, path_str, hub):
        raise GenesisError(f"project {project_id!r} (or its path) is already registered")

    # parse the editable artifacts; surface a clear error rather than writing garbage
    try:
        roadmap = yaml.safe_load(payload.get("roadmap_yaml") or "") or {}
        domain_schema = json.loads(payload.get("domain_schema_json") or "{}")
        io_schema = json.loads(payload.get("io_schema_json") or "{}")
    except (ValueError, yaml.YAMLError) as exc:
        raise GenesisError(f"could not parse an edited artifact: {exc}") from exc

    system_prompt = str(payload.get("system_prompt") or "")
    overlay = str(payload.get("overlay") or "")
    srs = str(payload.get("srs") or "")
    mindmap = payload.get("mindmap") or {}
    mindmap["id"] = project_id  # keep the board id aligned with the project

    cdir = context_dir(hub)
    proj_ctx = cdir / "projects"
    proj_ctx.mkdir(parents=True, exist_ok=True)

    files: list[str] = []

    def _write(p: Path, content: str) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if content.endswith("\n") else content + "\n",
                     encoding="utf-8", newline="")
        files.append(str(p))

    # The overlay carries the base system prompt so a sync delivers it into the project.
    overlay_doc = overlay.rstrip() + "\n\n---\n\n" + system_prompt
    _write(proj_ctx / f"{project_id}.md", overlay_doc)
    _write(proj_ctx / f"{project_id}.system.md", system_prompt)
    _write(proj_ctx / f"{project_id}.srs.md", srs)
    _write(proj_ctx / f"{project_id}.schema.json", json.dumps(domain_schema, indent=2))
    _write(proj_ctx / f"{project_id}.io_schema.json", json.dumps(io_schema, indent=2))
    _write(proj_ctx / f"{project_id}.roadmap.yaml",
           f"# Genesis-authored plan of record for {project_id}.\n"
           + yaml.safe_dump(roadmap, sort_keys=False, allow_unicode=True))

    # Persist the board under THIS hub (== repo in normal operation, where the
    # /api/mindmap loader reads). Round-trip through MindMap to validate it.
    board = MindMap.from_dict(mindmap)
    maps_dir = hub / "var" / "mindmaps"
    maps_dir.mkdir(parents=True, exist_ok=True)
    map_path = maps_dir / f"{project_id}.json"
    map_path.write_text(json.dumps(board.to_dict(), indent=2), encoding="utf-8", newline="")
    mindmap_id = project_id
    files.append(str(map_path))

    # project directory: create if greenfield, drop tangible docs, then seed + register
    proj_path = Path(path_str)
    created_dir = False
    if not proj_path.exists():
        proj_path.mkdir(parents=True, exist_ok=True)
        created_dir = True
    docs = proj_path / "docs"
    _write(docs / "SYSTEM_PROMPT.md", system_prompt)
    _write(docs / "SRS.md", srs)
    _write(docs / "schema.json", json.dumps(domain_schema, indent=2))
    _write(docs / "io_schema.json", json.dumps(io_schema, indent=2))

    registry_added = _append_registry(project_id, path_str, hub)
    _append_topology(meta, hub)
    ingested = _ingest_project(project_id, str(proj_path), hub)
    seeded = _seed_project(project_id, proj_path, hub)

    result = WriteResult(id=project_id, name=str(meta.get("name") or project_id),
                         path=str(proj_path), files=files, registry_added=registry_added,
                         seeded=seeded, ingested=ingested, mindmap_id=mindmap_id)
    result.files.append(f"(created project dir: {created_dir})")
    return result
