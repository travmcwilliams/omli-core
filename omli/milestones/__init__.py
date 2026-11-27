"""Milestones — derive "something finished" from append-only state, announce it once.

There is no milestone *record* and no `announced` flag anywhere, because a milestone is
not a new kind of state: it is a reading of state OMLi already keeps append-only
(Primitive 3). Two sources, both authoritative on their own:

* ``var/sprints.jsonl`` — the sprint lifecycle log (``SprintStore``); a sprint whose last
  event is ``done``.
* ``context/projects/<p>.roadmap.yaml`` — the plan-of-record; a sprint whose every
  requirement is ``done``, and the project's overall completion percentage.

Either source alone can produce a ``sprint_done``. That redundancy is deliberate: most
requirements are flipped by the reconcile gate, which never writes a lifecycle event, so
an emitter hooked onto ``SprintStore.set_phase`` would silently miss the majority of real
completions. Deriving instead of emitting also means detection is idempotent, needs no
daemon, and works from a cron wake-up with nothing else running.

Everything concrete — which channel, which bands, what the message says — lives in
``packs/milestone_policy.yaml`` (Primitive 1). This module names no project and no channel.

**Who announces is NOT decided here.** It is the project's notification level
(:mod:`omli.notify` over ``packs/notify_levels.yaml``), which admits the ``milestone`` event
class or does not. This pack used to carry its own per-project ``enabled`` tick, and two
opt-ins for one question is one too many: a project set to ``mute`` would have kept
announcing milestones because a different file said it could. The level is now the only
vocabulary and this pack is reduced to *where* an announcement goes, never *whether*. That
was the sign-off (design record §2: "milestone announcements must defer to the level rather
than keeping a second, contradictory opt-in. One vocabulary, one place").

**Consequence worth stating before it surprises someone.** The level's default is `med`,
which admits milestones — so every registered project now announces, where previously only
the ticked ones did. A project with years of history has every finished sprint "true now",
so run ``python -m omli.milestones --seed`` once before the first ``--execute`` after a
project starts announcing; the cap in ``max_per_run`` bounds the damage but does not prevent
it. Nothing here auto-seeds: silently baselining real milestones is how a genuine completion
would be lost.

Announcing is :mod:`omli.milestones.announce`; the optional review turn is
:mod:`omli.milestones.review`. CLI: ``python -m omli.milestones``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from omli.context.composer import hub_root
from omli.notify import announcing_projects
from omli.sprints.store import SprintStore
from omli.viz.roadmap import load_roadmap

_REPO = Path(__file__).resolve().parents[2]

#: Which class of event a milestone is, for the notify ladder (:mod:`omli.notify`). A fact
#: worth knowing that asks for nothing — distinct from a question that blocks a human, which
#: is why one level can admit the blocking kind and not this one.
EVENT_CLASS = "milestone"

#: The milestone kinds this module knows how to derive. Structural, like SprintStore's
#: PHASES — a pack may enable or disable them and word them, but not invent one, because
#: each kind is a distinct derivation over state, which is code.
KINDS: tuple[str, ...] = ("sprint_done", "roadmap_threshold")

#: Fields a pack template may interpolate. Validated at load time so a typo in a pack
#: fails loudly at load rather than at 3am inside a cron run.
TEMPLATE_FIELDS: tuple[str, ...] = (
    "project", "sprint", "band", "pct", "done", "total", "sprint_done", "sprint_total",
)


def default_policy_path() -> Path:
    return _REPO / "packs" / "milestone_policy.yaml"


class PolicyError(ValueError):
    """The milestone policy pack is malformed (fail loudly, never guess a default)."""


# --------------------------------------------------------------------------- #
# Policy (the pack)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Target:
    """Where one project's announcements go. A SELECTION of a Connection Registry
    resource — the registry still decides whether it is reachable."""

    connection_id: str
    channel: str
    sensitivity: str
    owner: str
    auto_post: bool


@dataclass(frozen=True)
class ReviewPolicy:
    enabled: bool
    model: str
    timeout_s: int
    max_chars: int


@dataclass(frozen=True)
class Policy:
    policy_version: str
    #: Project ids this pack states a per-project OVERRIDE for (a different channel, owner or
    #: floor), in pack order. Presence here grants nothing and absence denies nothing — that
    #: is the notify level's job. It was the announce allowlist until 2026-07-29.
    override_ids: tuple[str, ...]
    review: ReviewPolicy
    _defaults: dict
    _kinds: dict
    _projects: dict

    def kind_enabled(self, kind: str) -> bool:
        return bool(self._kinds.get(kind, {}).get("enabled"))

    def template(self, kind: str) -> str:
        return str(self._kinds.get(kind, {}).get("template", ""))

    def bands(self) -> tuple[int, ...]:
        return tuple(self._kinds.get("roadmap_threshold", {}).get("bands", ()))

    def target_for(self, project: str) -> Target:
        """Where `project`'s announcements go: the defaults, with any override applied.

        Answers for ANY project, including one this pack never names — which is the point,
        now that the pack is not the allowlist.
        """
        entry = self._projects.get(project, {})
        merged = {**self._defaults, **{k: v for k, v in entry.items()
                                       if k != "id" and v not in (None, "")}}
        return Target(connection_id=str(merged["connection_id"]),
                      channel=str(merged["channel"]),
                      sensitivity=str(merged["sensitivity"]),
                      owner=str(merged.get("owner", "unassigned")),
                      auto_post=bool(merged.get("auto_post", False)))

    @property
    def max_per_run(self) -> int:
        return int(self._defaults.get("max_per_run", 0) or 0)

    def render(self, kind: str, fields: dict[str, Any]) -> str:
        try:
            return self.template(kind).format(**fields).strip()
        except KeyError as exc:            # unreachable after load-time validation
            raise PolicyError(f"template for {kind!r} uses unknown field {exc}") from exc


def _require(data: dict, key: str, where: str) -> Any:
    if key not in data:
        raise PolicyError(f"milestone policy: {where} is missing required key {key!r}")
    return data[key]


def load_policy(path: str | Path | None = None) -> Policy:
    """Load + validate the milestone policy pack. Raises PolicyError on anything odd."""
    p = Path(path) if path else default_policy_path()
    if not p.exists():
        raise PolicyError(f"milestone policy pack not found: {p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise PolicyError(f"milestone policy: {p} is not a mapping")

    defaults = dict(_require(data, "defaults", "top level") or {})
    for key in ("connection_id", "channel", "sensitivity"):
        if not str(defaults.get(key, "")).strip():
            raise PolicyError(f"milestone policy: defaults.{key} is required and non-empty")

    raw_review = dict(data.get("review") or {})
    review = ReviewPolicy(enabled=bool(raw_review.get("enabled", False)),
                          model=str(raw_review.get("model", "") or ""),
                          timeout_s=int(raw_review.get("timeout_s", 120)),
                          max_chars=int(raw_review.get("max_chars", 220)))
    if review.max_chars <= 0 or review.timeout_s <= 0:
        raise PolicyError("milestone policy: review.max_chars / review.timeout_s must be > 0")

    kinds = dict(data.get("kinds") or {})
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        raise PolicyError(f"milestone policy: unknown kind(s) {unknown}; known: {list(KINDS)}")
    for name, cfg in kinds.items():
        if not cfg.get("enabled"):
            continue
        template = str(cfg.get("template", "") or "")
        if not template.strip():
            raise PolicyError(f"milestone policy: kind {name!r} is enabled with no template")
        try:
            template.format(**{f: "" for f in TEMPLATE_FIELDS})
        except (KeyError, IndexError) as exc:
            raise PolicyError(
                f"milestone policy: kind {name!r} template uses unknown field {exc}; "
                f"available: {list(TEMPLATE_FIELDS)}") from exc
    bands = kinds.get("roadmap_threshold", {}).get("bands") or []
    if kinds.get("roadmap_threshold", {}).get("enabled"):
        if not bands or not all(isinstance(b, int) and 0 < b <= 100 for b in bands):
            raise PolicyError("milestone policy: roadmap_threshold.bands must be "
                              "a non-empty list of ints in 1..100")

    projects, order = {}, []
    for entry in data.get("projects") or []:
        pid = str((entry or {}).get("id", "")).strip()
        if not pid:
            raise PolicyError("milestone policy: a projects[] entry has no id")
        # The second opt-in, refused rather than ignored. Ignoring it would leave a project
        # reading `enabled: false` here while announcing anyway — the exact contradiction this
        # change removes, and one nobody would think to look for.
        if "enabled" in (entry or {}):
            raise PolicyError(
                f"milestone policy: projects.{pid} carries 'enabled', which no longer gates "
                f"announcements. Whether a project announces is its notify level in "
                f"packs/projects.yaml (mute silences it); this pack only says where an "
                f"announcement goes. Delete the key.")
        projects[pid] = dict(entry)
        order.append(pid)

    return Policy(policy_version=str(data.get("policy_version", "")),
                  override_ids=tuple(order), review=review,
                  _defaults=defaults, _kinds=kinds, _projects=projects)


# --------------------------------------------------------------------------- #
# Milestones
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Milestone:
    """One derived, announceable fact. `id` is deterministic: the same milestone derived
    on any machine at any time has the same id, which is what makes the send ledger a
    sufficient dedup key with no extra bookkeeping."""

    id: str
    project: str
    kind: str
    sprint: str
    band: int
    done: int
    total: int
    pct: int
    sprint_done: int
    sprint_total: int
    text: str

    @property
    def title(self) -> str:
        subject = self.sprint or f"{self.band}%"
        return f"{self.project} — {subject}"

    def fields(self) -> dict[str, Any]:
        return {"project": self.project, "sprint": self.sprint, "band": self.band,
                "pct": self.pct, "done": self.done, "total": self.total,
                "sprint_done": self.sprint_done, "sprint_total": self.sprint_total}


def milestone_id(project: str, kind: str, key: str) -> str:
    digest = hashlib.sha1(f"{project}|{kind}|{key}".encode("utf-8")).hexdigest()
    return "mst-" + digest[:12]


def _counts(requirements: list[dict]) -> tuple[int, int]:
    """(done, in-scope total). Skipped requirements leave the denominator, so a sprint
    finished apart from work deliberately not done still counts as finished."""
    in_scope = [r for r in requirements if r.get("status") != "skipped"]
    return sum(1 for r in in_scope if r.get("status") == "done"), len(in_scope)


def detect(policy: Optional[Policy] = None, *, hub: Optional[Path] = None,
           projects: Optional[tuple[str, ...]] = None) -> list[Milestone]:
    """Every milestone currently TRUE for every project whose notify level admits one.

    Pure derivation — reads state, writes nothing, and says nothing about whether a
    milestone has been announced before. That question belongs to the ledger
    (:func:`omli.milestones.announce.announced_ids`), so detection stays a function of
    state alone and can be run freely.

    Who is swept comes from :func:`omli.notify.announcing_projects` — the ONE place the
    "does this project announce?" question is answered, for milestones and for the comms
    round trip alike. `projects` overrides that list for a caller narrowing the sweep (the
    CLI's ``--project``); it can only narrow what the level already admits, because the level
    is applied when the list is built, not here.
    """
    policy = policy or load_policy()
    hub = hub or hub_root()
    store = SprintStore(hub / "var" / "sprints.jsonl")
    if projects is None:
        projects = announcing_projects(EVENT_CLASS, hub=hub)

    out: list[Milestone] = []
    for project in projects:
        roadmap = load_roadmap(project, hub=hub)
        sprints = roadmap.get("sprints") or []
        stats = roadmap.get("stats") or {}
        done, total, pct = stats.get("done", 0), stats.get("total", 0), stats.get("pct", 0)
        if not total:
            continue

        if policy.kind_enabled("sprint_done"):
            phases = {sp.sprint: sp.phase for sp in store.for_project(project)}
            for sprint in sprints:
                name = sprint.get("name", "")
                s_done, s_total = _counts(sprint.get("requirements") or [])
                # An empty sprint is vacuously "all done" — announcing it would report a
                # hollow husk as an achievement, so a milestone needs real requirements.
                if not s_total:
                    continue
                if phases.get(name) != "done" and s_done != s_total:
                    continue
                fields = {"project": project, "sprint": name, "band": 0, "pct": pct,
                          "done": done, "total": total,
                          "sprint_done": s_done, "sprint_total": s_total}
                out.append(Milestone(
                    # The id carries the size the sprint finished AT, not just its name.
                    #
                    # Completion is not monotonic and the first version assumed it was.
                    # "SME Atlas S3" announced as finished, then a requirement was appended
                    # (2026-07-27) leaving it 5/6. Keyed on the name alone, its id never
                    # changed — so when it genuinely completed again the ledger suppressed
                    # it, and a real completion would have been lost permanently and
                    # silently. Appending to a finished sprint is ordinary work; intake does
                    # it constantly.
                    #
                    # "finished at 5 requirements" and "finished at 6" are different facts
                    # about different amounts of work, so they get different ids. The dedup
                    # still holds for the SAME completion: re-running announces nothing.
                    id=milestone_id(project, "sprint_done", f"{name}@{s_total}"),
                    project=project, kind="sprint_done", sprint=name, band=0,
                    done=done, total=total, pct=pct,
                    sprint_done=s_done, sprint_total=s_total,
                    text=policy.render("sprint_done", fields)))

        if policy.kind_enabled("roadmap_threshold"):
            crossed = [b for b in policy.bands() if pct >= b]
            if crossed:
                band = max(crossed)
                fields = {"project": project, "sprint": "", "band": band, "pct": pct,
                          "done": done, "total": total,
                          "sprint_done": 0, "sprint_total": 0}
                out.append(Milestone(
                    id=milestone_id(project, "roadmap_threshold", str(band)),
                    project=project, kind="roadmap_threshold", sprint="", band=band,
                    done=done, total=total, pct=pct, sprint_done=0, sprint_total=0,
                    text=policy.render("roadmap_threshold", fields)))
    return out
