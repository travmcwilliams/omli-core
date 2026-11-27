"""Turnaround view set — required before multiview 3D (not a mesh itself).

A single front photo → depth relief looks like stacked plates from the side.
This module defines the **angle pack** every character needs first:

  front | front_3q_left | side_left | back_3q_left | back
  (and optional right-side mirrors)

Views may be:
  - supplied by the operator (identity/*.jpg),
  - staged from a folder, or
  - generated externally (Imagine image_edit) and dropped into the pack.

Mesh Lab refuses multiview_loft until ``min_required_angles`` are present.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Canonical angle ids (order used for UI + validation).
ANGLE_SPECS: list[dict[str, str]] = [
    {
        "id": "front",
        "label": "Front",
        "filename": "view_front.png",
        "prompt_hint": "full body front orthographic view, T-pose or natural stand, facing camera",
    },
    {
        "id": "front_3q_left",
        "label": "Front ¾ left",
        "filename": "view_front_3q_left.png",
        "prompt_hint": "full body three-quarter view from front-left, same character and outfit",
    },
    {
        "id": "side_left",
        "label": "Side left",
        "filename": "view_side_left.png",
        "prompt_hint": "full body pure left-side profile orthographic, same character and outfit",
    },
    {
        "id": "back_3q_left",
        "label": "Back ¾ left",
        "filename": "view_back_3q_left.png",
        "prompt_hint": "full body three-quarter view from back-left, same character and outfit",
    },
    {
        "id": "back",
        "label": "Back",
        "filename": "view_back.png",
        "prompt_hint": "full body back orthographic view, same character and outfit",
    },
    {
        "id": "side_right",
        "label": "Side right",
        "filename": "view_side_right.png",
        "prompt_hint": "full body pure right-side profile orthographic, same character and outfit",
    },
    {
        "id": "front_3q_right",
        "label": "Front ¾ right",
        "filename": "view_front_3q_right.png",
        "prompt_hint": "full body three-quarter view from front-right, same character and outfit",
    },
]

# Aliases when ingesting existing likeness identity folders
_ALIAS_MAP: dict[str, list[str]] = {
    "front": ["body_front", "front", "view_front", "char_a_front", "char_b_front"],
    "back": ["body_back", "back", "view_back"],
    "side_left": ["body_side", "side", "side_left", "view_side", "view_side_left"],
    "side_right": ["side_right", "body_side_right", "view_side_right"],
    "front_3q_left": ["front_3q", "front_3q_left", "three_quarter", "view_front_3q_left"],
    "front_3q_right": ["front_3q_right", "view_front_3q_right"],
    "back_3q_left": ["back_3q", "back_3q_left", "view_back_3q_left"],
}


def angle_ids() -> list[str]:
    return [a["id"] for a in ANGLE_SPECS]


def required_ids(pack: dict | None = None) -> list[str]:
    raw = (pack or {}).get("turnaround") or {}
    req = raw.get("required_angles") or ["front", "side_left", "back"]
    return [str(x) for x in req]


def turnaround_dir(job_or_root: Path) -> Path:
    d = Path(job_or_root) / "turnaround"
    d.mkdir(parents=True, exist_ok=True)
    return d


def status(root: Path, pack: dict | None = None) -> dict[str, Any]:
    """Inventory of angles present under root/turnaround (or root itself)."""
    root = Path(root)
    tdir = root / "turnaround" if (root / "turnaround").is_dir() else root
    present: dict[str, Optional[str]] = {}
    for spec in ANGLE_SPECS:
        aid = spec["id"]
        hit = _find_angle_file(tdir, aid) or _find_angle_file(root, aid)
        present[aid] = str(hit) if hit else None
    req = required_ids(pack)
    missing = [a for a in req if not present.get(a)]
    return {
        "root": str(root),
        "turnaround_dir": str(tdir if tdir.is_dir() else root / "turnaround"),
        "angles": present,
        "required": req,
        "missing": missing,
        "ready_for_mesh": len(missing) == 0,
        "count_present": sum(1 for v in present.values() if v),
        "specs": ANGLE_SPECS,
    }


def stage_from_sources(
    dest_root: Path,
    *,
    front: str | Path | None = None,
    side: str | Path | None = None,
    back: str | Path | None = None,
    extra: dict[str, str | Path] | None = None,
    scan_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Copy known views into dest_root/turnaround with canonical names."""
    dest = turnaround_dir(dest_root)
    placed: dict[str, str] = {}

    def _place(aid: str, src: Path) -> None:
        if not src.is_file():
            return
        spec = next((s for s in ANGLE_SPECS if s["id"] == aid), None)
        name = spec["filename"] if spec else f"view_{aid}{src.suffix.lower() or '.png'}"
        # Prefer png extension from source if not png/jpg
        if src.suffix.lower() in (".jpg", ".jpeg", ".webp", ".png"):
            name = Path(name).with_suffix(src.suffix.lower()).name
        out = dest / name
        shutil.copy2(src, out)
        placed[aid] = str(out)

    if front:
        _place("front", Path(front))
    if side:
        _place("side_left", Path(side))
    if back:
        _place("back", Path(back))
    if extra:
        for aid, p in extra.items():
            _place(str(aid), Path(p))

    if scan_dir:
        sd = Path(scan_dir)
        if sd.is_dir():
            for spec in ANGLE_SPECS:
                if spec["id"] in placed:
                    continue
                hit = _find_angle_file(sd, spec["id"])
                if hit:
                    _place(spec["id"], hit)
            # Bring every image (¾, *_gen, extras) so paths_for_mesh can prefer gens
            for f in sd.iterdir():
                if not f.is_file():
                    continue
                if f.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
                    continue
                dest_f = dest / f.name
                if not dest_f.is_file():
                    shutil.copy2(f, dest_f)

    man = {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "placed": placed,
        "note": (
            "Turnaround views for multiview 3D. Generate missing angles with "
            "Imagine image_edit (same character, pure white/grey studio bg) "
            "before running multiview_loft."
        ),
        "generate_prompts": {
            s["id"]: _edit_prompt(s) for s in ANGLE_SPECS
        },
        "outfit_consistency": (
            "Pick one canonical outfit from the best reference frame and regenerate "
            "every angle with that outfit locked — wrap/layers must not appear/disappear."
        ),
    }
    (dest / "manifest.json").write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "turnaround_dir": str(dest), "placed": placed, "manifest": man}


def assert_ready_for_multiview(root: Path, pack: dict | None = None) -> dict[str, str]:
    """Return path map for required angles or raise ValueError listing gaps."""
    st = status(root, pack)
    if not st["ready_for_mesh"]:
        missing = ", ".join(st["missing"])
        raise ValueError(
            f"turnaround incomplete — need angles first: missing [{missing}]. "
            f"Stage or generate views under {st['turnaround_dir']} then rebuild. "
            "Do not run single-image depth_relief when you need a solid character."
        )
    out: dict[str, str] = {}
    for aid in required_ids(pack):
        p = st["angles"].get(aid)
        if p:
            out[aid] = p
    return out


def paths_for_mesh(root: Path, pack: dict | None = None) -> dict[str, Optional[str]]:
    """front / side / back paths for multiview_to_mesh (best available).

    Prefers ``*_gen`` siblings in the turnaround folder when present (higher-fidelity
    Imagine angles), then canonical names.
    """
    st = status(root, pack)
    ang = st["angles"]
    tdir = Path(st["turnaround_dir"])

    def _prefer(*candidates: Optional[str]) -> Optional[str]:
        for c in candidates:
            if c and Path(c).is_file():
                return c
        return None

    # Explicit gen overrides next to canonical files
    gen_side = tdir / "view_side_left_gen.jpg"
    gen_back = tdir / "view_back_gen.jpg"
    if not gen_side.is_file():
        gen_side = tdir / "view_side_left_gen.png"
    if not gen_back.is_file():
        gen_back = tdir / "view_back_gen.png"

    front = _prefer(ang.get("front"))
    side = _prefer(
        str(gen_side) if gen_side.is_file() else None,
        ang.get("side_left"),
        ang.get("side_right"),
    )
    back = _prefer(
        str(gen_back) if gen_back.is_file() else None,
        ang.get("back"),
    )
    return {
        "front": front,
        "side": side,
        "back": back,
        "front_3q_left": ang.get("front_3q_left"),
        "front_3q_right": ang.get("front_3q_right"),
        "back_3q_left": ang.get("back_3q_left"),
        "side_right": ang.get("side_right"),
    }


def _edit_prompt(spec: dict[str, str], outfit_lock: str = "") -> str:
    outfit = (outfit_lock or "").strip() or (
        "identical clothing on every angle: same top, bottoms/wrap, pattern, and layers — "
        "do not add or remove garments between views"
    )
    return (
        f"Same character as the reference: same face, hair, skin, and body proportions. "
        f"{outfit} "
        f"{spec['prompt_hint']}. Full body head-to-toe in frame, soft even studio lighting, "
        f"plain light grey background, photoreal game character turnaround frame, "
        f"no text, no watermark, no crop at knees. Clothing must match exactly on this angle."
    )


def _find_angle_file(folder: Path, angle_id: str) -> Optional[Path]:
    if not folder.is_dir():
        return None
    aliases = _ALIAS_MAP.get(angle_id, [angle_id])
    # exact canonical first
    for spec in ANGLE_SPECS:
        if spec["id"] == angle_id:
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                p = folder / Path(spec["filename"]).with_suffix(ext).name
                if p.is_file():
                    return p
            # also bare filename stem
            p2 = folder / spec["filename"]
            if p2.is_file():
                return p2
    files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in (
        ".png", ".jpg", ".jpeg", ".webp"
    )]
    lower = {f.stem.lower(): f for f in files}
    for alias in aliases:
        a = alias.lower()
        if a in lower:
            return lower[a]
        for stem, f in lower.items():
            if a in stem:
                return f
    return None
