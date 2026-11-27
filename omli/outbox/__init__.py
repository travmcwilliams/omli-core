"""Generic outbound outbox: draft artifact -> pending row -> human approval -> transport."""

from omli.outbox.core import (
    OutboxResult,
    approve_pending_smtp,
    append_row,
    compose_and_queue_smtp,
    compose_smtp_draft,
    count_sends_today,
    list_pending,
    queue_draft,
    read_ledger,
    read_rows,
    reject_pending,
)

__all__ = [
    "OutboxResult",
    "approve_pending_smtp",
    "append_row",
    "compose_and_queue_smtp",
    "compose_smtp_draft",
    "count_sends_today",
    "list_pending",
    "queue_draft",
    "read_ledger",
    "read_rows",
    "reject_pending",
]
