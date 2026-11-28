"""Extract system-level motifs from signals the platform already produced.

Pure reduction, no new state and no model call — the same discipline as ``omli/retro``,
applied at platform scope instead of sprint scope. Sources, both already owned by the hub:

  * ``var/artifacts.jsonl`` — the append-only chain. Gives the *macro* motifs: the shape a
    completed unit of work takes (``chain``) and the edges of the agent interaction graph
    (``handoff``). Nobody assigns either; they are what choreography produced.
  * ``var/events/YYYY-MM-DD.jsonl`` — the durable event sink. Gives the *micro* motifs:
    n-grams over one artifact's ordered gate/model/escalation sequence (``event``).

Every occurrence is stamped with the window it fell in and an evidence ref (a real artifact
id), so a pattern can always be walked back to the chain that produced it.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from omli.artifacts import Artifact, ArtifactStore
from omli.emergence.schema import MotifSpec, ObservatoryPolicy

# Separator between the steps of a motif signature. Chosen for readability in a terminal
# report; signatures are opaque keys everywhere else.
STEP = " -> "


@dataclass(frozen=True)
class Occurrence:
    """One sighting of one motif, in one window, with a pointer back to the evidence."""

    family: str
    signature: str
    window: str
    ref: str
    # Who produced the thing this motif was read off (chain family only; resolved by the
    # policy's `identity`). Empty where the family has no single producer to attribute to.
    producer: str = ""


@dataclass(frozen=True)
class CollectionStats:
    """What the collector actually read — so a report never overstates its coverage."""

    artifacts: int
    chain_roots: int
    event_windows: int
    event_rows: int
    truncated_windows: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "artifacts": self.artifacts,
            "chain_roots": self.chain_roots,
            "event_windows": self.event_windows,
            "event_rows": self.event_rows,
            "truncated_windows": list(self.truncated_windows),
        }


def _window_of(timestamp: str) -> str:
    """The window key an ISO timestamp falls in (day granularity: its date prefix)."""
    return (timestamp or "")[:10]


def _endpoint(artifact: Artifact, identity: str) -> str:
    """Name the producer of `artifact` at the resolution the policy asked for.

    ``agent`` alone is a class name; on a shared-core platform most work runs through the
    same base class, so it names the *machinery* rather than the role. ``agent_pack`` adds
    the pack, which is where Primitive 1 puts everything that makes one role differ from
    another — the only signal in provenance that separates them.
    """
    if identity == "agent_pack":
        return f"{artifact.provenance.agent}@{artifact.provenance.pack_name}"
    return artifact.provenance.agent


# -- chain motifs ------------------------------------------------------------------


def _roots(store: ArtifactStore) -> list[Artifact]:
    return [a for a in store.all() if not a.provenance.predecessor_ids]


def _paths(store: ArtifactStore, root: Artifact, spec: MotifSpec) -> Iterator[list[Artifact]]:
    """Every root -> leaf path under `root`, depth- and breadth-capped by the policy.

    Iterative DFS with a per-path visited set: the chain is append-only and a successor
    must name a later kind, so a cycle cannot legitimately exist — but a reducer that hangs
    on a malformed log is worse than one that skips the repeat.
    """
    emitted = 0
    stack: list[list[Artifact]] = [[root]]
    while stack:
        path = stack.pop()
        successors = store.successors(path[-1].id)
        seen = {a.id for a in path}
        onward = [s for s in successors if s.id not in seen]
        if not onward or len(path) >= spec.max_depth:
            yield path
            emitted += 1
            if emitted >= spec.max_paths_per_root:
                return
            continue
        for successor in onward:
            stack.append(path + [successor])


def chain_motifs(store: ArtifactStore, spec: MotifSpec) -> list[Occurrence]:
    """Kind-sequence of each root -> leaf path, windowed by when the path completed."""
    out: list[Occurrence] = []
    for root in _roots(store):
        producer = _endpoint(root, spec.identity)
        for path in _paths(store, root, spec):
            terminal = path[-1]
            out.append(Occurrence(
                family="chain",
                signature=STEP.join(a.kind for a in path),
                window=_window_of(terminal.created_at),
                ref=terminal.id,
                producer=producer,
            ))
    return out


def handoff_motifs(store: ArtifactStore, spec: MotifSpec) -> list[Occurrence]:
    """Edges of the agent interaction graph: producer(predecessor) -> producer(successor)."""
    out: list[Occurrence] = []
    for artifact in store.all():
        for predecessor_id in artifact.provenance.predecessor_ids:
            predecessor = store.get(predecessor_id)
            if predecessor is None:
                continue  # dangling link (partial log) — count nothing rather than guess
            out.append(Occurrence(
                family="handoff",
                signature=STEP.join((_endpoint(predecessor, spec.identity),
                                     _endpoint(artifact, spec.identity))),
                window=_window_of(artifact.created_at),
                ref=artifact.id,
            ))
    return out


# -- chain completeness ------------------------------------------------------------


@dataclass(frozen=True)
class ProducerCompleteness:
    """How often one producer's chains carry the artifact kinds the policy calls complete.

    Not a verdict. A path that never reaches a ``DecisionRecord`` may be a governance hole
    or may be a subsystem that legitimately makes no decision — the observatory can show
    the split and who owns it, but which producers *should* be complete is a human call.
    """

    producer: str
    paths: int
    complete: int
    missing: tuple[tuple[str, int], ...]  # kind -> paths that never reached it

    @property
    def complete_share(self) -> float:
        return self.complete / self.paths if self.paths else 0.0

    def to_dict(self) -> dict:
        return {
            "producer": self.producer, "paths": self.paths, "complete": self.complete,
            "complete_share": round(self.complete_share, 4),
            "missing": {kind: count for kind, count in self.missing},
        }


def completeness_by_producer(occurrences: Iterable[Occurrence],
                             required: Sequence[str]) -> list[ProducerCompleteness]:
    """Cross-tab chain paths by who produced them and whether they carry `required`.

    Counts *paths*, not roots: a root that fans out contributes one row per root -> leaf
    path, the same unit the ``chain`` motif family counts, so the two views agree.

    An empty `required` yields an empty result — with no policy statement about what a
    complete chain contains, there is nothing to report and nothing to infer.
    """
    wanted = tuple(required)
    if not wanted:
        return []
    paths: dict[str, int] = defaultdict(int)
    complete: dict[str, int] = defaultdict(int)
    missing: dict[str, Counter] = defaultdict(Counter)
    for occurrence in occurrences:
        if occurrence.family != "chain":
            continue
        producer = occurrence.producer or "(unattributed)"
        kinds = set(occurrence.signature.split(STEP))
        paths[producer] += 1
        absent = [kind for kind in wanted if kind not in kinds]
        if absent:
            for kind in absent:
                missing[producer][kind] += 1
        else:
            complete[producer] += 1
    rows = [
        ProducerCompleteness(
            producer=producer,
            paths=count,
            complete=complete.get(producer, 0),
            missing=tuple((kind, missing[producer][kind]) for kind in wanted
                          if missing[producer][kind]),
        )
        for producer, count in paths.items()
    ]
    rows.sort(key=lambda row: (-row.paths, row.producer))
    return rows


# -- event motifs ------------------------------------------------------------------


def event_windows(events_dir: str | Path, lookback: int) -> list[Path]:
    """The most recent `lookback` daily event files, oldest first.

    Filenames are the window keys (the sink rotates ``YYYY-MM-DD.jsonl``), so recency is a
    lexicographic sort — no timestamp re-derivation and no clock read.
    """
    directory = Path(events_dir)
    if not directory.exists():
        return []
    files = sorted(p for p in directory.glob("*.jsonl") if p.stem[:4].isdigit())
    return files[-lookback:] if lookback else files


def _event_sequences(path: Path, max_rows: int) -> tuple[dict[str, list[list[str]]], int, bool]:
    """Group one window's rows into per-artifact event sequences, split per run.

    Returns (segments_by_artifact, rows_read, truncated).

    Two ordering facts drive this, and getting either wrong manufactures motifs that never
    happened:

    * **File order is emission order.** The sink appends under a lock at emit time, so the
      line order of a daily file is the global order events actually occurred in. ``seq``
      is a *per-bus* counter, not a global one — sorting a busy day by it splices
      independent runs together and invents cycles ("pre_gate -> pre_gate -> pre_gate").
      So rows are consumed in file order and never re-sorted.
    * **One artifact's day is not one run.** The same artifact is re-gated across many runs
      over a day; concatenating those into one sequence would yield n-grams that straddle a
      run boundary. A bus's ``seq`` only ever increases within a run, so a non-increasing
      ``seq`` for an artifact marks a new run — the segment boundary used here.

    Malformed lines are skipped rather than raising: the sink is best-effort by design, and
    a torn tail must not blind the reducer.
    """
    segments: dict[str, list[list[str]]] = defaultdict(list)
    last_seq: dict[str, int] = {}
    rows = 0
    truncated = False
    with path.open("r", encoding="utf-8") as handle:
        for position, line in enumerate(handle):
            if rows >= max_rows:
                truncated = True
                break
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows += 1
            artifact_id = record.get("artifact")
            name = record.get("event")
            if not artifact_id or not name:
                continue
            key = str(artifact_id)
            raw_seq = record.get("seq")
            seq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) \
                else position
            runs = segments[key]
            if not runs or seq <= last_seq.get(key, -1):
                runs.append([])
            runs[-1].append(str(name))
            last_seq[key] = seq
    return dict(segments), rows, truncated


def event_motifs(events_dir: str | Path, spec: MotifSpec,
                 policy: Optional[ObservatoryPolicy] = None,
                 windows: Optional[Sequence[Path]] = None,
                 lookback: Optional[int] = None,
                 max_rows_per_window: Optional[int] = None,
                 ) -> tuple[list[Occurrence], int, int, list[str]]:
    """N-grams over each artifact's event sequence, one window (daily file) at a time.

    Returns (occurrences, windows_read, rows_read, truncated_window_keys). Windows are
    processed and discarded one at a time so a busy day's file is never held whole.

    The observatory passes its `policy` and gets the policy's window bounds. A caller that
    has explicit `windows` and its own row cap (the R2 harness reducing one arm) may pass
    those directly instead — the extractor is the same either way, which is the point: an
    experiment and an observation must not count motifs differently.
    """
    if policy is None and (windows is None or max_rows_per_window is None):
        raise ValueError(
            "event_motifs needs either a policy or explicit windows + max_rows_per_window")
    cap = (max_rows_per_window if max_rows_per_window is not None
           else policy.window.max_rows_per_window)
    files = list(windows) if windows is not None else event_windows(
        events_dir, lookback if lookback is not None else policy.window.lookback)
    out: list[Occurrence] = []
    rows_total = 0
    truncated: list[str] = []
    for path in files:
        window = path.stem
        sequences, rows, was_truncated = _event_sequences(path, cap)
        rows_total += rows
        if was_truncated:
            truncated.append(window)
        for artifact_id, runs in sequences.items():
            for names in runs:
                for gram in _ngrams(names, spec.ngram):
                    out.append(Occurrence(
                        family="event", signature=STEP.join(gram),
                        window=window, ref=artifact_id))
    return out, len(files), rows_total, truncated


def _ngrams(items: Sequence[str], size: int) -> Iterator[tuple[str, ...]]:
    for start in range(len(items) - size + 1):
        yield tuple(items[start:start + size])


# -- the whole collection ----------------------------------------------------------


def collect_occurrences(policy: ObservatoryPolicy, *,
                        artifacts_path: str | Path,
                        events_dir: str | Path,
                        lookback: Optional[int] = None,
                        ) -> tuple[list[Occurrence], CollectionStats]:
    """Every enabled family's occurrences, plus an honest account of what was read.

    `lookback` overrides the policy's window count for this read only — it decides how many
    daily event files are opened, so a widened run genuinely reads further back instead of
    trimming a fixed set of windows.
    """
    occurrences: list[Occurrence] = []
    store: Optional[ArtifactStore] = None
    artifacts = 0
    roots = 0

    chain_spec = policy.motif("chain")
    handoff_spec = policy.motif("handoff")
    if chain_spec or handoff_spec:
        log = Path(artifacts_path)
        store = ArtifactStore.from_log(log) if log.exists() else ArtifactStore()
        artifacts = len(store)
        roots = len(_roots(store))
        if chain_spec:
            occurrences.extend(chain_motifs(store, chain_spec))
        if handoff_spec:
            occurrences.extend(handoff_motifs(store, handoff_spec))

    event_spec = policy.motif("event")
    windows_read = rows_read = 0
    truncated: list[str] = []
    if event_spec:
        found, windows_read, rows_read, truncated = event_motifs(
            events_dir, event_spec, policy, lookback=lookback)
        occurrences.extend(found)

    return occurrences, CollectionStats(
        artifacts=artifacts, chain_roots=roots,
        event_windows=windows_read, event_rows=rows_read,
        truncated_windows=tuple(truncated),
    )


def restrict_to_recent(occurrences: Iterable[Occurrence], lookback: int) -> list[Occurrence]:
    """Drop occurrences outside the most recent `lookback` windows observed *per family*.

    The chain families window by artifact timestamp while the event family is already
    bounded by which daily files were read, so without this a five-week-old ingest run
    would be compared against a fortnight of events. Trimming per family (not globally)
    keeps one family's quiet stretch from evicting another's windows. "Most recent" is a
    lexicographic sort of window keys — no clock read, so a run stays reproducible.
    """
    rows = list(occurrences)
    if not rows or not lookback:
        return rows
    by_family: dict[str, set[str]] = defaultdict(set)
    for occurrence in rows:
        by_family[occurrence.family].add(occurrence.window)
    keep = {
        family: set(sorted(windows)[-lookback:])
        for family, windows in by_family.items()
    }
    return [o for o in rows if o.window in keep[o.family]]
