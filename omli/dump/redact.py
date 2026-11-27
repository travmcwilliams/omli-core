"""Serve-time sensitivity redaction for payloads that carry file-node previews.

A file node's ``meta`` pairs an AIMLi entity stamp with a plaintext
``text_preview`` of the dropped file. The stamp's ``Sensitivity`` decides
whether that preview may ship over HTTP: only levels strictly below
``Confidential`` (i.e. Public / Internal) pass through. Everything at or above
the floor — and any stamp whose Sensitivity is missing or unrecognized — is
redacted (fail closed, the post-gate spirit of Primitive 2).

This module NEVER mutates stored artifacts (Primitive 4): callers hand it the
dict they are about to serialize and get back a redacted copy; the snapshot
under ``var/mindmaps/`` keeps its full preview.

The sensitivity ladder is imported from ``omli.dump.classify`` — the module
that established it — rather than duplicated here. Same-package import, no
layering cycle (classify never imports redact).
"""

from __future__ import annotations

from typing import Any

from omli.dump.classify import SENSITIVITY_ORDER

# Sensitivities allowed to ship a plaintext preview: strictly below this floor.
_PREVIEW_FLOOR = "Confidential"
_PREVIEW_OK = frozenset(SENSITIVITY_ORDER[:SENSITIVITY_ORDER.index(_PREVIEW_FLOOR)])


def redact_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of node ``meta`` with ``text_preview`` redacted when required.

    Rules (fail closed):
      * no entity stamp                       -> meta passes through unchanged
      * Sensitivity in {Public, Internal}     -> preview intact
      * Sensitivity at/above Confidential     -> ``[redacted: <Sensitivity>]``
      * Sensitivity missing / unrecognized /
        stamp malformed (not a dict)          -> ``[redacted: unknown]``
    """
    if not isinstance(meta, dict) or "entity" not in meta or not meta.get("entity"):
        return meta                       # no stamp -> nothing to enforce
    if not meta.get("text_preview"):
        return meta                       # nothing to redact
    entity = meta.get("entity")
    sensitivity = entity.get("Sensitivity") if isinstance(entity, dict) else None
    if sensitivity in _PREVIEW_OK:
        return meta
    label = sensitivity if sensitivity in SENSITIVITY_ORDER else "unknown"
    out = dict(meta)
    out["text_preview"] = f"[redacted: {label}]"
    return out


# The exact placeholder strings redact_meta can emit — the save path checks
# incoming previews against this closed set (never a loose regex).
_PLACEHOLDERS = frozenset(
    f"[redacted: {label}]" for label in (*SENSITIVITY_ORDER, "unknown")
)


def is_redaction_placeholder(value: Any) -> bool:
    """True when ``value`` is exactly a placeholder ``redact_meta`` emits."""
    return isinstance(value, str) and value in _PLACEHOLDERS


def restore_meta_preview(meta: dict[str, Any],
                         prev_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Undo redaction wash-back on the save path.

    The board GET redacts ``text_preview`` at serialization time, so a client
    that round-trips the payload (load -> edit -> save) echoes the placeholder
    back. Persisting it would overwrite the stored plaintext preview — exactly
    the snapshot damage this module promises never to cause. When the incoming
    preview is a placeholder and the node's prior snapshot ``meta`` holds a
    real one, restore the prior value; otherwise return ``meta`` unchanged.
    """
    if not isinstance(meta, dict) or not is_redaction_placeholder(meta.get("text_preview")):
        return meta
    prior = (prev_meta or {}).get("text_preview") if isinstance(prev_meta, dict) else None
    if not prior or is_redaction_placeholder(prior):
        return meta                       # nothing real to restore
    out = dict(meta)
    out["text_preview"] = prior
    return out


def redact_board(board: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a serialized board with every node's meta redacted."""
    nodes = board.get("nodes")
    if not isinstance(nodes, list):
        return board
    out = dict(board)
    out["nodes"] = [
        {**n, "meta": redact_meta(n.get("meta") or {})} if isinstance(n, dict) else n
        for n in nodes
    ]
    return out
