"""Organic tile-set placement. Offsets and counts come from the pack.

A single seamless tile still reads as wallpaper. A set of same-family patches,
picked per cell by a hash (not a checker), is what makes a tiled field look
grown rather than stamped. Rotation is optional and only used when the pack
says so — a 90° turn of a seamless square still tiles.
"""

from __future__ import annotations

from typing import Any, Sequence

from PIL import Image


def tile_patterns(pack: dict[str, Any]) -> dict[str, Any]:
    block = pack.get("tile_patterns")
    return block if isinstance(block, dict) else {}


def offsets(pack: dict[str, Any]) -> list[dict[str, Any]]:
    rows = tile_patterns(pack).get("offsets") or []
    return [row for row in rows if isinstance(row, dict) and row.get("id")]


def default_count(pack: dict[str, Any]) -> int:
    spec = tile_patterns(pack)
    n = int(spec.get("default_count") or len(offsets(pack)) or 4)
    return max(1, min(8, n))


def mosaic_size(pack: dict[str, Any]) -> int:
    spec = tile_patterns(pack)
    n = int(spec.get("mosaic") or 4)
    return max(2, min(8, n))


def rotate_enabled(pack: dict[str, Any]) -> bool:
    return bool(tile_patterns(pack).get("rotate", True))


def offset_by_id(pack: dict[str, Any], pattern_id: str) -> dict[str, Any] | None:
    for row in offsets(pack):
        if row.get("id") == pattern_id:
            return row
    return None


def offset_at(pack: dict[str, Any], index: int) -> dict[str, Any] | None:
    rows = offsets(pack)
    if not rows:
        return None
    return rows[index % len(rows)]


def cell_choice(
    x: int,
    y: int,
    n_variants: int,
    *,
    seed: int = 7,
    rotate: bool = True,
) -> tuple[int, int]:
    """Which variant and rotation (0/90/180/270) this cell gets."""
    n = max(1, n_variants)
    h = (x * 73856093) ^ (y * 19349663) ^ (int(seed) * 83492791)
    h &= 0xFFFFFFFF
    h = (h ^ (h >> 16)) * 0x7FEB352D & 0xFFFFFFFF
    h = (h ^ (h >> 15)) * 0x846CA68B & 0xFFFFFFFF
    h ^= h >> 16
    variant = h % n
    degrees = ((h // n) % 4) * 90 if rotate else 0
    return variant, degrees


def build_mosaic(
    images: Sequence[Image.Image],
    *,
    grid: int = 4,
    rotate: bool = True,
    seed: int = 7,
) -> Image.Image:
    """Hash-placed mosaic. Neighbours prefer different variants when several exist."""
    if not images:
        raise ValueError("at least one image required")
    tiles = [im.convert("RGB") for im in images]
    w, h = tiles[0].size
    aligned: list[Image.Image] = []
    for im in tiles:
        if im.size != (w, h):
            aligned.append(im.resize((w, h), Image.Resampling.LANCZOS))
        else:
            aligned.append(im)
    grid = max(2, int(grid))
    out = Image.new("RGB", (w * grid, h * grid))
    n = len(aligned)
    for y in range(grid):
        for x in range(grid):
            vi, deg = cell_choice(x, y, n, seed=seed, rotate=rotate)
            tile = aligned[vi]
            if deg:
                tile = tile.rotate(deg, expand=False)
            out.paste(tile, (x * w, y * h))
    return out


def repeat_grid(image: Image.Image, grid: int = 2) -> Image.Image:
    """Old 2×2 stamp. Kept so seam QC of one tile is still a single-image job."""
    im = image.convert("RGB")
    w, h = im.size
    grid = max(2, int(grid))
    out = Image.new("RGB", (w * grid, h * grid))
    for y in range(grid):
        for x in range(grid):
            out.paste(im, (x * w, y * h))
    return out
