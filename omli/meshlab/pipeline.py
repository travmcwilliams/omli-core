"""Mesh Lab job pipeline: image → GLB (+ optional FBX) under pack roots."""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from omli.meshcore.export_gltf import write_glb
from omli.meshcore.export_obj import write_obj
from omli.meshlab.multiview import multiview_to_mesh
from omli.meshlab.quality import evaluate_mesh
from omli.meshlab.relief import image_to_relief_mesh
from omli.meshlab.visual_hull import load_orbit_extra_views, visual_hull_to_mesh
from omli.meshlab import turnaround as turnaround_mod

# Local methods implemented in this package (cloud_* stays pack-listed but unwired).
_LOCAL_METHODS = frozenset({"depth_relief", "multiview_loft", "visual_hull", "triposr"})

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_PACK = _REPO / "packs" / "meshlab.yaml"


def load_pack(path: Path | None = None) -> dict[str, Any]:
    p = path or DEFAULT_PACK
    with open(p, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("meshlab pack must be a mapping")
    return data


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_id(value: str, fallback: str = "mesh") -> str:
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in (value or "").strip())
    cleaned = cleaned.strip("._") or fallback
    return cleaned[:64]


def output_root(pack: dict) -> Path:
    raw = pack.get("output_root") or "var/meshlab"
    root = Path(str(raw)).expanduser()
    if not root.is_absolute():
        root = _REPO / root
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def under_library(path: Path, pack: dict) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for raw in pack.get("library_roots") or []:
        root = Path(str(raw)).expanduser().resolve()
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    # Also allow repo-relative var/meshlab for tests
    try:
        resolved.relative_to((_REPO / "var" / "meshlab").resolve())
        return True
    except (ValueError, OSError):
        return False


def method_cfg(pack: dict, method_id: str | None) -> dict[str, Any]:
    methods = list(pack.get("methods") or [])
    if method_id:
        hit = next((m for m in methods if m.get("id") == method_id), None)
        if hit is None:
            raise KeyError(f"unknown method_id {method_id!r}")
        if hit.get("enabled") is False:
            raise ValueError(f"method {method_id!r} is disabled in pack")
        return hit
    for m in methods:
        if m.get("default") and m.get("enabled") is not False:
            return m
    if methods:
        return methods[0]
    raise ValueError("no methods in meshlab pack")


def build_from_image(
    image_path: str | Path,
    *,
    pack: dict | None = None,
    method_id: str | None = None,
    job_id: str | None = None,
    label: str | None = None,
    knobs: dict | None = None,
    side_path: str | Path | None = None,
    back_path: str | Path | None = None,
    write_obj_also: bool = True,
    run_blender_fbx: bool = False,
    copy_to_drop: bool = True,
) -> dict[str, Any]:
    """Run the image→mesh pipeline. Returns a job dict (also written as manifest).

    For ``multiview_loft``, pass ``side_path`` / ``back_path`` (or knobs side/back)
    to lock photo detail onto a solid body instead of a paper relief.
    """
    pack = pack or load_pack()
    image_path = Path(image_path)
    if not image_path.is_file():
        raise FileNotFoundError(str(image_path))

    limits = pack.get("limits") or {}
    max_bytes = int(limits.get("max_upload_bytes") or 40_000_000)
    size = image_path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"image too large ({size} > {max_bytes} bytes)")

    method = method_cfg(pack, method_id)
    mid = str(method.get("id") or "visual_hull")
    if mid not in _LOCAL_METHODS:
        raise ValueError(
            f"method {mid!r} not implemented locally — use one of "
            f"{sorted(_LOCAL_METHODS)} or drop a cloud GLB under output_root/manual/"
        )

    base_knobs = dict(method.get("knobs") or {})
    if knobs:
        base_knobs.update(knobs)
    # Clamp against pack limits
    max_side_cap = int(limits.get("max_side_px") or 512)
    base_knobs["max_side"] = min(int(base_knobs.get("max_side") or 320), max_side_cap)
    dmin = float(limits.get("min_depth_scale") or 0.05)
    dmax = float(limits.get("max_depth_scale") or 0.8)
    if "depth_scale" in base_knobs:
        base_knobs["depth_scale"] = float(
            max(dmin, min(float(base_knobs.get("depth_scale") or 0.45), dmax))
        )
    base_knobs["target_height_m"] = float(
        base_knobs.get("target_height_m")
        or limits.get("default_target_height_m")
        or 1.80
    )
    base_knobs["use_rembg"] = bool(base_knobs.get("use_rembg", True))

    jid = _safe_id(job_id or f"m{uuid.uuid4().hex[:10]}")
    stem = _safe_id(label or image_path.stem)
    job_dir = output_root(pack) / jid
    job_dir.mkdir(parents=True, exist_ok=True)

    # --- Turnaround staging (always) ---
    side_p = Path(side_path) if side_path else None
    back_p = Path(back_path) if back_path else None
    if base_knobs.get("side_path"):
        side_p = Path(str(base_knobs["side_path"]))
    if base_knobs.get("back_path"):
        back_p = Path(str(base_knobs["back_path"]))
    if side_p is None or back_p is None:
        side_p, back_p = _auto_views(image_path, side_p, back_p)

    # Also scan parent/identity and any knobs turnaround_dir
    scan = None
    if base_knobs.get("turnaround_dir"):
        scan = Path(str(base_knobs["turnaround_dir"]))
    elif image_path.parent.name == "identity":
        scan = image_path.parent
    elif image_path.parent.name == "turnaround":
        scan = image_path.parent

    turnaround_mod.stage_from_sources(
        job_dir,
        front=image_path,
        side=side_p,
        back=back_p,
        scan_dir=scan,
    )
    tstat = turnaround_mod.status(job_dir, pack)

    # Gate: solid multi-view methods require complete turnaround
    requires_ta = bool(
        method.get(
            "requires_turnaround",
            mid in ("multiview_loft", "visual_hull"),
        )
    )
    if requires_ta and not tstat["ready_for_mesh"]:
        # Write partial job manifest so UI can show missing angles
        partial = {
            "ok": False,
            "error": "turnaround_incomplete",
            "job_id": jid,
            "method_id": mid,
            "turnaround": tstat,
            "message": (
                "Create multi-angle images FIRST (front, side, back minimum), "
                "then rebuild mesh. Single front photos produce plate-like side profiles."
            ),
            "paths": {"job_dir": str(job_dir), "turnaround_dir": tstat["turnaround_dir"]},
        }
        (job_dir / "manifest.json").write_text(
            json.dumps(partial, indent=2) + "\n", encoding="utf-8"
        )
        raise ValueError(
            partial["message"]
            + f" Missing: {tstat['missing']}. Staged what we had under {tstat['turnaround_dir']}."
        )

    # Resolve mesh inputs from turnaround pack
    vpaths = turnaround_mod.paths_for_mesh(job_dir, pack)
    source_copy = Path(vpaths["front"] or image_path)
    side_copy = Path(vpaths["side"]) if vpaths.get("side") else None
    back_copy = Path(vpaths["back"]) if vpaths.get("back") else None
    side_right = Path(vpaths["side_right"]) if vpaths.get("side_right") else None

    # Optional dense orbit extras (photogram folder)
    orbit_dir = base_knobs.get("orbit_dir") or base_knobs.get("photogram_dir")
    if orbit_dir is None and scan is not None:
        cand = Path(scan) / "photogram" if (Path(scan) / "photogram").is_dir() else None
        if cand is None and Path(scan).name == "turnaround":
            sibling = Path(scan).parent / "photogram"
            cand = sibling if sibling.is_dir() else None
        orbit_dir = str(cand) if cand else None
    extras = load_orbit_extra_views(orbit_dir) if orbit_dir else []

    bridge_meta: dict[str, Any] | None = None
    if mid == "visual_hull":
        mesh = visual_hull_to_mesh(
            source_copy,
            side_path=side_copy,
            back_path=back_copy,
            side_right_path=side_right,
            extra_views=extras or None,
            max_side=int(base_knobs["max_side"]),
            grid_xy=int(base_knobs.get("grid_xy") or 56),
            grid_z=int(base_knobs.get("grid_z") or 112),
            target_height_m=float(base_knobs["target_height_m"]),
            use_rembg=bool(base_knobs["use_rembg"]),
        )
    elif mid == "multiview_loft":
        mesh = multiview_to_mesh(
            source_copy,
            side_path=side_copy,
            back_path=back_copy,
            front_3q_path=vpaths.get("front_3q_left"),
            back_3q_path=vpaths.get("back_3q_left"),
            side_right_path=side_right,
            max_side=int(base_knobs["max_side"]),
            rings=int(base_knobs.get("rings") or 96),
            segments=int(base_knobs.get("segments") or 48),
            target_height_m=float(base_knobs["target_height_m"]),
            use_rembg=bool(base_knobs["use_rembg"]),
        )
    elif mid == "triposr":
        from omli.meshlab import local as local_bridge
        from omli.meshlab.io_mesh import load_mesh_file, normalize_standing_height

        lt = pack.get("local_triposr") or {}
        venv = str(lt.get("venv_python") or "").strip()
        if not venv:
            raise ValueError(
                "triposr requires packs/meshlab.yaml local_triposr.venv_python (CUDA venv)"
            )
        tsr_dir = job_dir / "triposr"
        tsr_dir.mkdir(parents=True, exist_ok=True)
        # Plumbing failures (missing interpreter / runner script / timeout) come back as
        # LocalRunError, which is a RuntimeError and names the path but not the method.
        # The caller's contract for an unavailable method is a ValueError that says WHICH
        # method is unavailable -- same shape as the empty-venv_python branch above -- so
        # translate rather than letting the bridge's own type escape the pipeline.
        try:
            result = local_bridge.run_triposr(
                venv_python=venv,
                image_path=str(source_copy.resolve()),
                out_dir=str(tsr_dir),
                model_id=str(
                    lt.get("model_id") or base_knobs.get("model_id") or "stabilityai/TripoSR"
                ),
                mc_resolution=int(
                    base_knobs.get("mc_resolution") or lt.get("mc_resolution") or 256
                ),
                foreground_ratio=float(
                    base_knobs.get("foreground_ratio") or lt.get("foreground_ratio") or 0.85
                ),
                remove_bg=bool(base_knobs.get("remove_bg", lt.get("remove_bg", True))),
                device=str(base_knobs.get("device") or lt.get("device") or "cuda"),
                dtype=str(base_knobs.get("dtype") or lt.get("dtype") or "float16"),
                repo_root=str(lt.get("repo_root") or ""),
                timeout_s=float(lt.get("timeout_s") or 1800),
            )
        except local_bridge.LocalRunError as exc:
            raise ValueError(f"triposr unavailable: {exc}") from exc
        if not result.ok or not result.mesh_path:
            raise RuntimeError(
                f"triposr failed: {result.error or 'no mesh_path'} "
                f"(gen_s={result.gen_s}, vram={result.peak_vram_gb})"
            )
        mesh = normalize_standing_height(
            load_mesh_file(result.mesh_path),
            target_height_m=float(base_knobs["target_height_m"]),
        )
        bridge_meta = {
            "tool": "triposr",
            "mesh_path": result.mesh_path,
            "gen_s": result.gen_s,
            "peak_vram_gb": result.peak_vram_gb,
            **dict(result.meta),
        }
        mesh.meta["bridge"] = bridge_meta
        mesh.meta["method"] = "triposr"
        mesh.meta["source_image"] = str(source_copy)
    else:
        mesh = image_to_relief_mesh(
            source_copy,
            max_side=int(base_knobs["max_side"]),
            depth_scale=float(base_knobs.get("depth_scale") or 0.45),
            target_height_m=float(base_knobs["target_height_m"]),
            use_rembg=bool(base_knobs["use_rembg"]),
        )
    mesh.meta["name"] = stem

    quality = evaluate_mesh(mesh, pack=pack, method_id=mid)
    # Deterministic post-gate: solid methods that are paper-thin fail closed
    fail_on_thin = bool((pack.get("quality") or {}).get("fail_closed_on_thin", True))
    if fail_on_thin and not quality["preview_only"] and not quality["solid_ok"]:
        fail_job = {
            "ok": False,
            "error": "quality_gate_failed",
            "job_id": jid,
            "method_id": mid,
            "quality": quality,
            "message": (
                "Mesh failed solid quality gate (paper-thin plate). "
                "Use visual_hull / multiview_loft with front+side+back, "
                "or accept depth_relief as preview-only."
            ),
            "turnaround": tstat,
            "paths": {"job_dir": str(job_dir)},
        }
        (job_dir / "manifest.json").write_text(
            json.dumps(fail_job, indent=2) + "\n", encoding="utf-8"
        )
        raise ValueError(fail_job["message"] + f" Findings: {quality['all_findings']}")

    glb_path = job_dir / f"{stem}.glb"
    write_glb(mesh, glb_path, name=stem)

    obj_path = None
    if write_obj_also:
        obj_path = job_dir / f"{stem}.obj"
        write_obj(mesh, obj_path, target="blender")

    fbx_path = None
    blender_log = None
    if run_blender_fbx:
        fbx_path, blender_log = _try_blender_fbx(pack, glb_path, job_dir / f"{stem}_ue.fbx")

    drops: dict[str, str] = {}
    if copy_to_drop:
        drops = _copy_to_drops(pack, glb_path, fbx_path)

    lo, hi = mesh.bounds()
    notes = {
        "visual_hull": (
            "visual_hull = multi-angle silhouette carving (local scanner-style solid). "
            "Passes turn/thinness gate when side+back exist. Not finger-level topology."
        ),
        "multiview_loft": (
            "multiview_loft = elliptical loft from silhouettes + photo paint. "
            "Solid but can twist if angles misaligned."
        ),
        "depth_relief": (
            "depth_relief is a 2.5D plate (preview). Fails solid/turn test by design."
        ),
    }
    job = {
        "ok": True,
        "job_id": jid,
        "created_at": _now(),
        "method_id": mid,
        "label": stem,
        "source_image": str(source_copy),
        "paths": {
            "job_dir": str(job_dir),
            "glb": str(glb_path),
            "obj": str(obj_path) if obj_path else None,
            "fbx": str(fbx_path) if fbx_path else None,
            "manifest": str(job_dir / "manifest.json"),
        },
        "drops": drops,
        "mesh": {
            "vertex_count": mesh.vertex_count(),
            "triangle_count": mesh.triangle_count(),
            "bounds_m": {"min": list(lo), "max": list(hi)},
            "size_m": list(mesh.size()),
            "has_vertex_colors": bool(mesh.colors),
            "has_uvs": bool(mesh.uvs),
            "meta": dict(mesh.meta),
        },
        "quality": quality,
        "knobs": base_knobs,
        "orbit_views_used": len(extras),
        "import": {
            "blender": [
                "File → Import → glTF 2.0 (.glb)",
                str(glb_path),
                "Mesh is Y-up metres in glTF; Blender converts on import.",
            ],
            "unreal": [
                "Content Browser → Import → select the .glb",
                "Or drop into: " + (drops.get("unreal") or "(export_drop.unreal)"),
                "Interchange: static mesh + vertex colors; scale is metres→cm on import.",
                "Optional FBX (Z-up cm prep): " + (str(fbx_path) if fbx_path else "not generated"),
            ],
        },
        "quality_note": notes.get(mid, notes["visual_hull"]),
        "views": {
            "front": str(source_copy),
            "side": str(side_copy) if side_copy else None,
            "back": str(back_copy) if back_copy else None,
            "side_right": str(side_right) if side_right else None,
            "orbit_dir": str(orbit_dir) if orbit_dir else None,
        },
        "turnaround": tstat,
        "blender_log": blender_log,
    }
    (job_dir / "manifest.json").write_text(
        json.dumps(job, indent=2) + "\n", encoding="utf-8"
    )
    return job


def _auto_views(
    front: Path,
    side: Optional[Path],
    back: Optional[Path],
) -> tuple[Optional[Path], Optional[Path]]:
    """If front is body_front.jpg under identity/, pick body_side / body_back."""
    parent = front.parent
    name = front.name.lower()
    if side is None:
        for cand in (
            parent / "body_side.jpg",
            parent / "body_side.png",
            parent / "view_side_left.png",
            parent / "view_side_left.jpg",
            parent / name.replace("front", "side"),
        ):
            if cand.is_file() and cand.resolve() != front.resolve():
                side = cand
                break
    if back is None:
        for cand in (
            parent / "body_back.jpg",
            parent / "body_back.png",
            parent / "view_back.png",
            parent / "view_back.jpg",
            parent / name.replace("front", "back"),
        ):
            if cand.is_file() and cand.resolve() != front.resolve():
                back = cand
                break
    return side, back


def prepare_turnaround(
    front_path: str | Path,
    *,
    pack: dict | None = None,
    job_id: str | None = None,
    label: str | None = None,
    side_path: str | Path | None = None,
    back_path: str | Path | None = None,
    scan_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Stage a turnaround folder only (no mesh). Returns status + generate prompts."""
    pack = pack or load_pack()
    front_path = Path(front_path)
    if not front_path.is_file():
        raise FileNotFoundError(str(front_path))
    jid = _safe_id(job_id or f"ta_{uuid.uuid4().hex[:10]}")
    stem = _safe_id(label or front_path.stem)
    job_dir = output_root(pack) / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    side_p = Path(side_path) if side_path else None
    back_p = Path(back_path) if back_path else None
    if side_p is None or back_p is None:
        side_p, back_p = _auto_views(front_path, side_p, back_p)
    scan = Path(scan_dir) if scan_dir else None
    if scan is None and front_path.parent.name in ("identity", "turnaround"):
        scan = front_path.parent
    staged = turnaround_mod.stage_from_sources(
        job_dir,
        front=front_path,
        side=side_p,
        back=back_p,
        scan_dir=scan,
    )
    st = turnaround_mod.status(job_dir, pack)
    result = {
        "ok": True,
        "job_id": jid,
        "label": stem,
        "step": "turnaround",
        "turnaround": st,
        "staged": staged,
        "next": (
            "Generate missing angles (Imagine image_edit from front ref), drop into "
            f"{st['turnaround_dir']}, then POST from-image with method visual_hull "
            "and knobs.turnaround_dir pointing at that folder."
            if not st["ready_for_mesh"]
            else "Turnaround ready — run visual_hull (or multiview_loft) mesh build."
        ),
    }
    (job_dir / "turnaround_status.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    return result


def list_jobs(pack: dict | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
    pack = pack or load_pack()
    root = output_root(pack)
    caps = pack.get("limits") or {}
    max_list = int(caps.get("max_jobs_list") or 100)
    limit = max(1, min(int(limit), max_list))
    items: list[dict[str, Any]] = []
    if not root.is_dir():
        return items
    for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not child.is_dir() or child.name.startswith("."):
            continue
        man = child / "manifest.json"
        if man.is_file():
            try:
                data = json.loads(man.read_text(encoding="utf-8-sig"))
                items.append(
                    {
                        "job_id": data.get("job_id") or child.name,
                        "created_at": data.get("created_at"),
                        "label": data.get("label"),
                        "method_id": data.get("method_id"),
                        "glb": (data.get("paths") or {}).get("glb"),
                        "triangle_count": (data.get("mesh") or {}).get("triangle_count"),
                    }
                )
            except Exception:
                items.append({"job_id": child.name, "error": "manifest unreadable"})
        else:
            items.append({"job_id": child.name, "note": "no manifest"})
        if len(items) >= limit:
            break
    return items


def _try_blender_fbx(
    pack: dict, glb: Path, fbx_out: Path
) -> tuple[Optional[Path], Optional[str]]:
    blender = Path(str(pack.get("blender_exe") or ""))
    script = Path(str(pack.get("blender_prep_script") or ""))
    if not blender.is_file() or not script.is_file():
        return None, "blender or prep script not configured/present"
    try:
        proc = subprocess.run(
            [str(blender), "--background", "--python", str(script), "--", str(glb), str(fbx_out)],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        log = (proc.stdout or "")[-2000:] + "\n" + (proc.stderr or "")[-1000:]
        if fbx_out.is_file():
            return fbx_out, log
        return None, log
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def _copy_to_drops(
    pack: dict, glb: Path, fbx: Optional[Path]
) -> dict[str, str]:
    drops: dict[str, str] = {}
    cfg = pack.get("export_drop") or {}
    for key, fname in (("blender", glb), ("unreal", fbx or glb)):
        raw = cfg.get(key)
        if not raw:
            continue
        dest_dir = Path(str(raw)).expanduser()
        if not dest_dir.is_absolute():
            dest_dir = _REPO / dest_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / fname.name
        shutil.copy2(fname, dest)
        drops[key] = str(dest)
    return drops
