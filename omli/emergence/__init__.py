"""Emergence observatory — measure the system-level patterns choreography produces.

OMLi has no orchestrator by design: agents react to events and to the append-only artifact
chain, and nothing centrally drives them (``omli/events/__init__.py``). That makes the
platform's macro behaviour genuinely emergent — local rules, no global controller — and it
also means nobody can say what that behaviour IS by reading the code. This package answers
it from evidence: it reduces the chain and the durable event log into recurring motifs
(chain shapes, agent-handoff edges, gate/model event n-grams), then scores each motif's
recurrence across windows to separate the stable attractors from bursts and drift.

Read-only over the platform, deterministic, and offline — the same reduction discipline as
``omli/retro``, at platform scope instead of sprint scope. Its only writes are its own
append-only report (opt-in) and UNAPPROVED lessons via the Reflector (opt-in), which is the
sole admissible form of acting on a detected pattern: the strong "self-organizing" reading,
where detected patterns feed back into packs or routing, is the auto-tuning anti-pattern
Primitive 5 forbids and is deliberately not built (see
``docs/design/complexity-emergence-clarification.md``, reading R3).

All thresholds are data (``packs/emergence_observatory.yaml``); this package names none.

Two halves, one ruler. The observatory sees what the platform DID and by construction
cannot say why — no observation distinguishes a pattern the configuration causes from one
the workload causes. ``harness.py`` (R2) is the counterfactual half: it varies one pack
parameter at a time against a seeded corpus, through the REAL gate sandwich, and measures
the result with this package's own extractor so an experiment and an observation can never
disagree about what a motif is. Its verdict is evidence a human reads; it adopts nothing.

R2 is deliberately NOT re-exported here — import it as ``omli.emergence.harness``. A
package that imports its own ``python -m``-able module makes that module load twice, and
the resulting RuntimeWarning is a genuine hazard, not cosmetic: two module objects mean two
copies of any module-level state.

This is the v1 instrument for emergence: it *measures* emergence rather than producing it.

Dry-run:  ``python -m omli.emergence``            (R1 — observe)
          ``python -m omli.emergence.harness``    (R2 — experiment)
"""

from omli.emergence.collect import (
    STEP,
    CollectionStats,
    Occurrence,
    chain_motifs,
    collect_occurrences,
    event_motifs,
    event_windows,
    handoff_motifs,
    restrict_to_recent,
)
from omli.emergence.engine import (
    EMERGENCE_LOG,
    LESSON_CATEGORY,
    POLICY_PACK,
    EmergenceReport,
    ObservatoryStore,
    run_observatory,
)
from omli.emergence.schema import (
    MOTIF_FAMILIES,
    POLICY_STATUSES,
    WINDOW_GRANULARITIES,
    MotifSpec,
    ObservatoryPolicy,
    PolicyError,
    Thresholds,
    load_policy,
    parse_policy,
)
from omli.emergence.stability import CLASSIFICATIONS, MotifStability, classify, summarize

__all__ = [
    "CLASSIFICATIONS",
    "EMERGENCE_LOG",
    "LESSON_CATEGORY",
    "MOTIF_FAMILIES",
    "POLICY_PACK",
    "POLICY_STATUSES",
    "STEP",
    "WINDOW_GRANULARITIES",
    "CollectionStats",
    "EmergenceReport",
    "MotifSpec",
    "MotifStability",
    "ObservatoryPolicy",
    "ObservatoryStore",
    "Occurrence",
    "PolicyError",
    "Thresholds",
    "chain_motifs",
    "classify",
    "collect_occurrences",
    "event_motifs",
    "event_windows",
    "handoff_motifs",
    "load_policy",
    "parse_policy",
    "restrict_to_recent",
    "run_observatory",
    "summarize",
]
