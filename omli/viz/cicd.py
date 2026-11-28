"""CI/CD pipeline scanner — reads a project's *real* GitHub Actions workflows and
normalizes them into an orderable pipeline the warehouse draws.

This reflects reality, not aspiration: a project with no ``.github/workflows`` returns
``status="none"`` (and we still note any *other* CI system detected at the repo root, so
"no GitHub Actions" is an honest finding rather than a blind spot). We parse the workflow
files that exist and classify each job into a canonical stage bucket (lint → type-check →
test → security → build → deploy). We do **not** claim live pass/fail: that would need the
GitHub Actions API. What we show is the *configured* pipeline, straight from the YAML.

Domain-free (Primitive 1): nothing here hardcodes a project. The caller passes a filesystem
path; the registry (``packs/projects.yaml``) is the only place names map to paths.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import yaml

# Canonical left-to-right pipeline order. Every job maps to exactly one bucket; the
# graphic draws only the buckets actually present, in this order.
_STAGE_ORDER = ["lint", "typecheck", "test", "security", "build", "deploy", "other"]
_STAGE_LABEL = {
    "lint": "Lint", "typecheck": "Type-check", "test": "Test",
    "security": "Security", "build": "Build", "deploy": "Deploy", "other": "Job",
}
_STAGE_ICON = {
    "lint": "🧹", "typecheck": "🔍", "test": "🧪",
    "security": "🛡️", "build": "📦", "deploy": "🚀", "other": "⚙️",
}

# Other CI systems we detect (repo-root relative) so "no GitHub Actions" is honest.
_OTHER_CI = {
    ".gitlab-ci.yml": "GitLab CI",
    "azure-pipelines.yml": "Azure Pipelines",
    "Jenkinsfile": "Jenkins",
    ".travis.yml": "Travis CI",
    ".circleci/config.yml": "CircleCI",
    "bitbucket-pipelines.yml": "Bitbucket Pipelines",
    ".drone.yml": "Drone CI",
}

# Deploy-target inference: substring found anywhere in a deploy job's steps → a label.
_DEPLOY_HINTS = [
    ("azure/login", "Azure"), ("azure-ai-ml", "Azure ML"), ("azure", "Azure"),
    ("aws-actions", "AWS"), ("google-github-actions", "GCP"), ("gcloud", "GCP"),
    ("gh-action-pypi-publish", "PyPI"), ("pypi", "PyPI"), ("npm publish", "npm"),
    ("action-gh-release", "GitHub Release"), ("gh-pages", "GitHub Pages"),
    ("ghcr.io", "GHCR"), ("docker/build-push", "Container registry"),
    ("vercel", "Vercel"), ("netlify", "Netlify"), ("cloudflare", "Cloudflare"),
    ("heroku", "Heroku"),
]


def _parse(f: Path) -> Optional[dict]:
    """Load one workflow file; None if it is missing/unreadable/not a mapping."""
    try:
        data = yaml.safe_load(f.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _steps_text(job: dict) -> str:
    """All ``uses`` + ``run`` + ``name`` text of a job's steps, lowercased, for sniffing."""
    bits: list[str] = []
    for step in job.get("steps") or []:
        if isinstance(step, dict):
            for k in ("uses", "run", "name"):
                v = step.get(k)
                if isinstance(v, str):
                    bits.append(v)
    return "\n".join(bits).lower()


def _classify(job_id: str, job: dict) -> str:
    """Bucket a job into one canonical pipeline stage.

    Two passes, name first: a job whose *name* declares its role wins over whatever
    incidental tools its steps run (a job called ``lint`` that also runs ``mypy`` is a
    Lint stage, not Type-check). Only when the name is uninformative do we infer from
    the steps. Within each pass, deploy/build are matched before test/lint because a
    deploy job commonly re-runs tests; and a plain ``docker build-push`` (``push:false``)
    stays a Build — only real deploy actions (azure/aws/pypi/release) become Deploy.
    """
    name = f"{job_id} {job.get('name', '')}".lower()
    body = _steps_text(job)

    def nh(*keys: str) -> bool:  # the job NAME says so
        return any(k in name for k in keys)

    def bh(*keys: str) -> bool:  # the job's STEPS run it
        return any(k in body for k in keys)

    # pass 1 — the job name declares its role
    if nh("deploy", "release", "publish", "delivery", "promote"):
        return "deploy"
    if nh("build", "package", "compile", "image", "docker"):
        return "build"
    if nh("security", "audit", "codeql", "trivy", "bandit", "snyk", "semgrep"):
        return "security"
    if nh("test", "pytest", "unit", "e2e", "integration", "spec", "coverage"):
        return "test"
    if nh("type", "mypy", "tsc", "typecheck"):
        return "typecheck"
    if nh("lint", "format", "style", "ruff", "flake8", "black", "eslint", "prettier"):
        return "lint"

    # pass 2 — infer from the steps the job actually runs
    if bh("azure/login", "aws-actions", "google-github-actions",
          "gh-action-pypi-publish", "action-gh-release", "actions-gh-pages"):
        return "deploy"
    if bh("docker/build-push-action", "docker/setup-buildx"):
        return "build"
    if bh("bandit", "trivy", "codeql", "snyk", "semgrep", "gitleaks", "pip-audit"):
        return "security"
    if bh("pytest", "npm test", "go test", "jest", "vitest", "unittest", "tox"):
        return "test"
    if bh("mypy", "pyright", "tsc ", "npx tsc"):
        return "typecheck"
    if bh("ruff ", "flake8", "black ", "eslint", "prettier", "isort", "golangci"):
        return "lint"
    return "other"


def _needs(job: dict) -> list[str]:
    n = job.get("needs")
    if isinstance(n, str):
        return [n]
    if isinstance(n, list):
        return [str(x) for x in n]
    return []


def _runs_on(job: dict) -> str:
    r = job.get("runs-on")
    if isinstance(r, str):
        return r
    if isinstance(r, list):
        return ", ".join(str(x) for x in r)
    if isinstance(r, dict):
        return str(r.get("group") or r.get("labels") or "")
    return ""


def _external_actions(job: dict) -> list[str]:
    out: list[str] = []
    for step in job.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("uses"), str):
            out.append(step["uses"])
    return out


def _deploy_targets(job: dict) -> set[str]:
    hay = _steps_text(job) + " " + str(job.get("name", "")).lower()
    found: set[str] = set()
    for key, label in _DEPLOY_HINTS:
        if key in hay:
            found.add(label)
    return found


def _triggers(wf: dict) -> list[str]:
    """The workflow's trigger events, with branch filters when present.

    Note the GitHub Actions YAML gotcha: the bare key ``on:`` is parsed by PyYAML
    (YAML 1.1) as the boolean ``True``, not the string ``"on"`` — so we look under both.
    """
    on: Any = wf.get("on")
    if on is None:
        on = wf.get(True)
    out: list[str] = []
    if isinstance(on, str):
        out.append(on)
    elif isinstance(on, list):
        out.extend(str(x) for x in on)
    elif isinstance(on, dict):
        for ev, spec in on.items():
            label = str(ev)
            if isinstance(spec, dict):
                br = spec.get("branches") or spec.get("branches-ignore")
                if isinstance(br, list) and br:
                    label += ":" + ",".join(str(b) for b in br)
                elif isinstance(br, str):
                    label += ":" + br
            out.append(label)
    return out


def scan_cicd(path: Optional[str]) -> dict:
    """Full CI/CD picture for one project, straight from its real workflow files.

    Returns a dict the warehouse renders directly::

        {
          "provider": "github-actions" | None,
          "status":   "active" | "none",
          "root":     ".github/workflows" | None,
          "workflows": [ {file, name, triggers, jobs:[{id,name,stage,needs,steps,uses,
                          runs_on,conditional}]} ],
          "stages":   [ {key,label,icon,jobs:[job names]} ]  # ordered, only present ones
          "summary":  {workflows, jobs, has_deploy, deploy_targets, stage_keys},
          "other_ci": ["GitLab CI", ...]   # detected non-GHA systems, honesty
        }
    """
    result: dict[str, Any] = {
        "provider": None, "status": "none", "root": None,
        "workflows": [], "stages": [], "summary": {}, "other_ci": [],
    }
    if not path:
        return result
    root = Path(path)
    if not root.is_dir():
        return result

    for rel, label in _OTHER_CI.items():
        if (root / rel).exists():
            result["other_ci"].append(label)

    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return result
    files = sorted(p for p in wf_dir.iterdir()
                   if p.is_file() and p.suffix in (".yml", ".yaml"))
    if not files:
        return result

    workflows: list[dict] = []
    stage_jobs: dict[str, list[str]] = {}
    total_jobs = 0
    deploy_targets: set[str] = set()

    for f in files:
        wf = _parse(f)
        if wf is None:
            workflows.append({"file": f.name, "name": f.stem, "error": "unparseable",
                              "triggers": [], "jobs": []})
            continue
        jobs_raw = wf.get("jobs")
        jobs: list[dict] = []
        if isinstance(jobs_raw, dict):
            for jid, jdef in jobs_raw.items():
                if not isinstance(jdef, dict):
                    continue
                stage = _classify(str(jid), jdef)
                jobs.append({
                    "id": str(jid), "name": jdef.get("name", str(jid)), "stage": stage,
                    "needs": _needs(jdef), "steps": len(jdef.get("steps") or []),
                    "uses": _external_actions(jdef), "runs_on": _runs_on(jdef),
                    "conditional": bool(jdef.get("if")),
                })
                stage_jobs.setdefault(stage, []).append(str(jdef.get("name", jid)))
                total_jobs += 1
                if stage == "deploy":
                    deploy_targets |= _deploy_targets(jdef)
        workflows.append({"file": f.name, "name": wf.get("name") or f.stem,
                          "triggers": _triggers(wf), "jobs": jobs})

    stages = [{"key": s, "label": _STAGE_LABEL[s], "icon": _STAGE_ICON[s],
               "jobs": stage_jobs[s]} for s in _STAGE_ORDER if s in stage_jobs]

    result.update({
        "provider": "github-actions", "status": "active", "root": ".github/workflows",
        "workflows": workflows, "stages": stages,
        "summary": {
            "workflows": len(files), "jobs": total_jobs,
            "has_deploy": "deploy" in stage_jobs,
            "deploy_targets": sorted(deploy_targets),
            "stage_keys": [s["key"] for s in stages],
        },
    })
    return result


def cicd_summary(path: Optional[str]) -> dict:
    """A lightweight roll-up of :func:`scan_cicd`, for the fleet grid + family badges."""
    c = scan_cicd(path)
    s = c.get("summary", {})
    return {
        "status": c["status"], "provider": c["provider"],
        "stage_keys": s.get("stage_keys", []), "workflows": s.get("workflows", 0),
        "jobs": s.get("jobs", 0), "has_deploy": s.get("has_deploy", False),
        "deploy_targets": s.get("deploy_targets", []), "other_ci": c.get("other_ci", []),
    }
