"""Issues — first-class, append-only issue records across every project (Loop 3).

The learning pipeline's missing observation stream: bugs, blockers, and anomalies
land as durable JSONL records (``var/issues.jsonl``) with project + severity +
provenance refs, and are closed by append-only resolution markers — the same
never-mutate discipline as lessons (``omli/agents/reflector.py``). logdb ingests the
file like any other log, so issues become queryable and embeddable alongside
lessons, retros, and transcripts — training-corpus raw material.
"""

from omli.issues.store import Issue, IssueStore

__all__ = ["Issue", "IssueStore"]
