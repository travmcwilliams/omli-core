"""The project document: layers, clips, effects, masks, and what validates them.

One JSON file per project, media referenced by ``clip_id`` into a library
manifest and never copied. Measured on realistic projects: 60 KB without roto,
5 MB with thirty 15-second roto masks, and 6 ms to autosave the 5 MB case with
fsync. The document is text, diffable, and a fork is a file copy.

Roto is 96% of the bytes in a heavy project. That is expected and left alone -
splitting it into sidecars would buy parse time the measurements say we are not
short of, at the cost of the single-file property that makes forking trivial.

Time model, stated once because everything downstream depends on it:

``t0`` / ``t1``   position on the OUTPUT timeline, in seconds
``src_in``        offset into the SOURCE clip where this shot starts
``speed``         source seconds consumed per output second

So a clip at ``t0=4, t1=8, src_in=30, speed=2`` shows source 30s-38s during
output seconds 4-8. Keeping output and source time in separate fields is what
lets speed change without moving anything on the timeline.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from omli.editlab import keyframes as kf

SCHEMA = 1

#: Layer kinds. Video layers composite; audio layers mix; fx layers hold
#: free-floating effects that apply to whatever is beneath them.
LAYER_KINDS = ("video", "audio", "fx")

#: How a transition looks during its overlap. Every one of them dissolves
#: underneath, so a transition is always a valid cross-fade first.
TRANSITION_KINDS = ("dissolve", "flash", "whip", "zoom", "glitch")
LAYER_TRANSITIONS = TRANSITION_KINDS


class DocumentError(ValueError):
    pass


@dataclass
class Layer:
    id: str
    kind: str = "video"
    name: str = ""
    #: stacking order; higher composites on top. Not the list index, so
    #: reordering does not have to rewrite every clip's layer reference.
    index: int = 0
    muted: bool = False
    opacity: Any = 100.0
    blend: str = "normal"


@dataclass
class Mask:
    #: rect | ellipse | polygon | bezier | linear | radial | chroma | matte
    kind: str = "ellipse"
    #: geometry, per kind. Animatable. See masks.py for what each kind reads.
    params: dict[str, Any] = field(default_factory=dict)
    feather: Any = 0.0
    invert: bool = False
    #: how this mask combines with the ones before it on the same clip
    combine: str = "intersect"   # intersect | add | subtract


@dataclass
class EffectRef:
    name: str
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


@dataclass
class Clip:
    id: str
    layer: str
    #: library id; resolved against the clip library, never a path
    clip_id: str = ""
    t0: float = 0.0
    t1: float = 0.0
    src_in: float = 0.0
    speed: float = 1.0
    opacity: Any = 100.0
    blend: str = "normal"
    transform: dict[str, Any] = field(default_factory=dict)
    effects: list[EffectRef] = field(default_factory=list)
    masks: list[Mask] = field(default_factory=list)
    #: crossfade INTO this clip from whatever precedes it on the same layer
    transition_s: float = 0.0
    #: HOW that crossfade looks. dissolve | flash | whip | zoom | glitch.
    #: All of them still cross-fade underneath - the kind adds what happens
    #: DURING the overlap, so a transition can never leave a gap.
    transition_kind: str = "dissolve"
    caption: str = ""
    #: which audio track this clip's sound feeds. Empty = the first audio
    #: track. Without this every clip lands on one track, and a music bed can
    #: never exist separately from dialogue - so nothing can duck under
    #: anything.
    audio_track: str = ""
    gain_db: Any = 0.0
    #: for generated/still sources that have no library entry
    source: str = ""

    @property
    def duration(self) -> float:
        return max(0.0, float(self.t1) - float(self.t0))

    @property
    def src_span(self) -> float:
        """Source seconds this clip consumes."""
        rate = self.speed if self.speed and self.speed > 0 else 1.0
        return self.duration * rate

    def src_at(self, t: float) -> float:
        """Source time for an output time inside this clip."""
        rate = self.speed if self.speed and self.speed > 0 else 1.0
        return float(self.src_in) + (float(t) - float(self.t0)) * rate

    def covers(self, t: float) -> bool:
        return float(self.t0) <= float(t) < float(self.t1)


@dataclass
class FxSpan:
    """A free-floating effect: applies to everything beneath it for a range."""
    id: str
    layer: str
    name: str
    t0: float = 0.0
    t1: float = 0.0
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def covers(self, t: float) -> bool:
        return float(self.t0) <= float(t) < float(self.t1)


@dataclass
class AudioTrack:
    id: str
    name: str = ""
    gain_db: Any = 0.0
    pan: Any = 0.0
    muted: bool = False
    solo: bool = False
    #: ordered processing chain, e.g. [{"name":"eq","params":{...}}]
    chain: list[dict[str, Any]] = field(default_factory=list)
    #: id of the track this one ducks under, or "" for none
    duck_under: str = ""


@dataclass
class Slot:
    """A replaceable clip in a template."""
    clip: str
    wants: dict[str, Any] = field(default_factory=dict)
    label: str = ""


@dataclass
class Project:
    name: str
    fps: int = 30
    resolution: tuple[int, int] = (1080, 1920)
    format: str = "vertical"
    look: str = ""
    schema: int = SCHEMA
    #: fork lineage - the project this was branched from, and at which snapshot
    parent: str = ""
    parent_snapshot: str = ""
    created: str = ""
    layers: list[Layer] = field(default_factory=list)
    clips: list[Clip] = field(default_factory=list)
    fx: list[FxSpan] = field(default_factory=list)
    audio: list[AudioTrack] = field(default_factory=list)
    master: dict[str, Any] = field(default_factory=dict)
    slots: list[Slot] = field(default_factory=list)
    #: an authored subtitle script - timed lines written by a human, distinct
    #: from clip captions (labels) and from transcribed speech. Kept on the
    #: project because it belongs to the edit, not to any one clip.
    script: list[dict[str, Any]] = field(default_factory=list)
    #: Attributions this project is REQUIRED to carry - CC-BY material credits
    #: the creator as a condition of the licence, so the obligation belongs in
    #: the document and travels into every export rather than living in a text
    #: file next to the source that somebody has to remember to copy.
    credits: list[str] = field(default_factory=list)
    notes: str = ""

    # ---- structure ------------------------------------------------------

    @property
    def duration(self) -> float:
        ends = [float(c.t1) for c in self.clips] + [float(f.t1) for f in self.fx]
        return max(ends) if ends else 0.0

    def layer(self, layer_id: str) -> Layer | None:
        for lay in self.layers:
            if lay.id == layer_id:
                return lay
        return None

    def video_layers(self) -> list[Layer]:
        """Bottom to top - the order a compositor stacks them in."""
        return sorted([l for l in self.layers if l.kind == "video"],
                      key=lambda l: l.index)

    def clips_on(self, layer_id: str) -> list[Clip]:
        return sorted([c for c in self.clips if c.layer == layer_id],
                      key=lambda c: float(c.t0))

    def clips_at(self, t: float) -> list[Clip]:
        """Every VIDEO clip live at ``t``, bottom layer first.

        Audio-layer clips are excluded on purpose: a music bed is a clip like
        any other and belongs on the timeline, but it has no picture. Without
        this filter the compositor tried to open a video reader on a WAV and
        the whole render died on "could not read frame size".
        """
        order = {l.id: l.index for l in self.layers if l.kind == "video"}
        live = [c for c in self.clips if c.covers(t) and order.get(c.layer) is not None]
        return sorted(live, key=lambda c: order.get(c.layer, 0))

    def video_clips(self) -> list[Clip]:
        """Clips that contribute picture. The set the renderer needs readers for."""
        video = {l.id for l in self.layers if l.kind == "video"}
        return [c for c in self.clips if c.layer in video]

    def fx_at(self, t: float) -> list[FxSpan]:
        order = {l.id: l.index for l in self.layers}
        live = [f for f in self.fx if f.enabled and f.covers(t)]
        return sorted(live, key=lambda f: order.get(f.layer, 0))

    def media_ids(self) -> set[str]:
        return {c.clip_id for c in self.clips if c.clip_id}

    # ---- serialisation --------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["resolution"] = list(self.resolution)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Project":
        def take(kind, rows, *, req=()):
            out = []
            for row in rows or []:
                fields = set(kind.__dataclass_fields__)
                missing = [r for r in req if not row.get(r)]
                if missing:
                    raise DocumentError(
                        f"{kind.__name__} missing {', '.join(missing)}: {row!r}")
                out.append(kind(**{k: v for k, v in row.items() if k in fields}))
            return out

        clips = []
        for row in data.get("clips") or []:
            row = dict(row)
            row["effects"] = [EffectRef(**{k: v for k, v in e.items()
                                           if k in EffectRef.__dataclass_fields__})
                              for e in (row.get("effects") or [])]
            row["masks"] = [Mask(**{k: v for k, v in m.items()
                                    if k in Mask.__dataclass_fields__})
                            for m in (row.get("masks") or [])]
            fields = set(Clip.__dataclass_fields__)
            if not row.get("id") or not row.get("layer"):
                raise DocumentError(f"clip needs id and layer: {row!r}")
            clips.append(Clip(**{k: v for k, v in row.items() if k in fields}))

        res = data.get("resolution") or (1080, 1920)
        return cls(
            name=str(data.get("name") or ""),
            fps=int(data.get("fps") or 30),
            resolution=(int(res[0]), int(res[1])),
            format=str(data.get("format") or "vertical"),
            look=str(data.get("look") or ""),
            schema=int(data.get("schema") or SCHEMA),
            parent=str(data.get("parent") or ""),
            parent_snapshot=str(data.get("parent_snapshot") or ""),
            created=str(data.get("created") or ""),
            layers=take(Layer, data.get("layers"), req=("id",)),
            clips=clips,
            fx=take(FxSpan, data.get("fx"), req=("id", "layer", "name")),
            audio=take(AudioTrack, data.get("audio"), req=("id",)),
            master=dict(data.get("master") or {}),
            slots=take(Slot, data.get("slots"), req=("clip",)),
            script=[dict(x) for x in (data.get("script") or [])],
            credits=[str(x) for x in (data.get("credits") or [])],
            notes=str(data.get("notes") or ""),
        )

    def save(self, path: Path) -> None:
        """Write atomically - an autosave interrupted mid-write must not
        destroy the project it was saving."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), separators=(",", ":")),
                       encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "Project":
        if not path.exists():
            raise DocumentError(f"no project at {path}")
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------
# validation - every rejection names a reason, before anything is rendered
# --------------------------------------------------------------------------

def validate(proj: Project, library: Mapping[str, Any] | None = None,
             effects: Iterable[str] | None = None) -> list[str]:
    """Every reason this project cannot render, as plain sentences."""
    problems: list[str] = []
    known_fx = set(effects) if effects is not None else None

    if proj.schema != SCHEMA:
        problems.append(
            f"document schema {proj.schema} but this build understands {SCHEMA}")
    if proj.fps <= 0:
        problems.append("fps must be positive")
    w, h = proj.resolution
    if w <= 0 or h <= 0:
        problems.append(f"resolution {w}x{h} is not renderable")

    layer_ids = [l.id for l in proj.layers]
    dupes = {i for i in layer_ids if layer_ids.count(i) > 1}
    if dupes:
        problems.append(f"duplicate layer ids: {', '.join(sorted(dupes))}")
    for lay in proj.layers:
        if lay.kind not in LAYER_KINDS:
            problems.append(f"layer {lay.id}: unknown kind {lay.kind!r}")

    clip_ids = [c.id for c in proj.clips]
    dupes = {i for i in clip_ids if clip_ids.count(i) > 1}
    if dupes:
        problems.append(f"duplicate clip ids: {', '.join(sorted(dupes))}")

    if not proj.clips:
        problems.append("project has no clips")

    for c in proj.clips:
        where = f"clip {c.id}"
        if c.layer not in layer_ids:
            problems.append(f"{where}: layer {c.layer!r} does not exist")
        if c.t1 <= c.t0:
            problems.append(f"{where}: ends at or before it starts")
        if c.speed <= 0:
            problems.append(f"{where}: speed must be greater than zero")
        if c.transition_s < 0:
            problems.append(f"{where}: transition is negative")
        if c.transition_kind and c.transition_kind not in LAYER_TRANSITIONS:
            problems.append(
                f"{where}: unknown transition {c.transition_kind!r} - known: "
                f"{', '.join(LAYER_TRANSITIONS)}")
        if c.duration and c.transition_s >= c.duration:
            problems.append(
                f"{where}: a {c.transition_s:.2f}s transition is longer than "
                f"the {c.duration:.2f}s clip it joins")
        if c.src_in < 0:
            problems.append(f"{where}: source in-point is negative")
        if c.audio_track and c.audio_track not in [a.id for a in proj.audio]:
            problems.append(
                f"{where}: audio track {c.audio_track!r} does not exist")

        if library is not None and c.clip_id:
            src = library.get(c.clip_id)
            if src is None:
                problems.append(f"{where}: {c.clip_id!r} is not in the clip library")
            else:
                if not getattr(src, "exists", True):
                    problems.append(f"{where}: media file is missing from disk")
                dur = getattr(src, "duration_s", None)
                if dur and c.src_in + c.src_span > float(dur) + 0.05:
                    problems.append(
                        f"{where}: needs source up to {c.src_in + c.src_span:.2f}s "
                        f"of a {float(dur):.2f}s clip")
        elif library is not None and not c.clip_id and not c.source:
            problems.append(f"{where}: has neither a library id nor a source")

        for e in c.effects:
            if known_fx is not None and e.name not in known_fx:
                problems.append(f"{where}: unknown effect {e.name!r}")
        for i, m in enumerate(c.masks, 1):
            problems.extend(f"{where}, mask {i}: {p}" for p in _mask_problems(m))

    # overlapping clips on ONE layer is the classic corrupt-timeline bug: two
    # clips both claiming the same instant means the composite order is
    # undefined, and it renders as a flicker rather than an error
    for lay in proj.layers:
        ordered = proj.clips_on(lay.id)
        for a, b in zip(ordered, ordered[1:]):
            if float(b.t0) < float(a.t1) - 1e-6:
                overlap = float(a.t1) - float(b.t0)
                if abs(overlap - float(b.transition_s)) > 1e-3:
                    problems.append(
                        f"layer {lay.id}: {a.id} and {b.id} overlap by "
                        f"{overlap:.3f}s without a matching transition")

    for f in proj.fx:
        if f.layer not in layer_ids:
            problems.append(f"fx {f.id}: layer {f.layer!r} does not exist")
        if f.t1 <= f.t0:
            problems.append(f"fx {f.id}: ends at or before it starts")
        if known_fx is not None and f.name not in known_fx:
            problems.append(f"fx {f.id}: unknown effect {f.name!r}")

    audio_ids = [a.id for a in proj.audio]
    for a in proj.audio:
        if a.duck_under and a.duck_under not in audio_ids:
            problems.append(
                f"audio track {a.id}: ducks under {a.duck_under!r}, which does not exist")
        if a.duck_under == a.id:
            problems.append(f"audio track {a.id}: cannot duck under itself")

    slot_clips = {s.clip for s in proj.slots}
    for missing in slot_clips - set(clip_ids):
        problems.append(f"slot references clip {missing!r}, which does not exist")

    return problems


def _mask_problems(m: Mask) -> list[str]:
    out: list[str] = []
    if m.combine not in ("intersect", "add", "subtract"):
        out.append(f"unknown combine mode {m.combine!r}")
    if m.kind in ("polygon", "bezier"):
        pts = m.params.get("points") or m.params.get("path")
        if not pts:
            out.append(f"{m.kind} mask has no points")
    if m.kind == "matte" and not m.params.get("matte_id"):
        out.append("matte mask names no cached matte")
    if m.kind == "chroma" and "key" not in m.params:
        out.append("chroma mask has no key colour")
    return out
