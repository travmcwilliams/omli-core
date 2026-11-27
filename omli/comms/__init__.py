"""Comms — asking a human a question and recording their answer as artifacts.

The outbound half (transports, redaction, the approval queue, the append-only outbox
ledger) already lives in ``omli.notes.send``; the governed channel scope lives in the
Connection Registry. This package adds the missing half: turning "a session finished and
needs a decision" into a `Spec`, and a human's reply into a linked `DecisionRecord`.

Plan of record: ``docs/design/terminal-slack-roundtrip.proposed.md`` (open questions signed
off 2026-07-26) and the two ``comms —`` sprints in ``context/projects/omli.roadmap.yaml``.

No new artifact kind is introduced. A question is a `Spec` carrying its options as payload
data; an answer is a `DecisionRecord` naming that Spec in ``predecessor_ids``. That mapping
is the whole reason this needed no spine change.
"""

from omli.comms.desk import DeskPersona, DeskSnapshot, desk_snapshot, load_desk
from omli.comms.roundtrip import SessionQuestion, QuestionResult, ask_session_question

# The outbound outbox state machine (compose -> queue -> human approve -> transport) lives in
# ``omli.outbox``; it is re-exported here because ``omli.comms`` is where callers look for it
# and because the mail-approval path was previously reachable under this name. Re-export, not
# reimplementation — there is exactly one outbox in the process.
from omli.outbox.core import (
    approve_pending_smtp,
    compose_and_queue_smtp,
    compose_smtp_draft,
    list_pending,
    queue_draft,
    read_ledger,
    reject_pending,
)

__all__ = [
    "SessionQuestion", "QuestionResult", "ask_session_question",
    "DeskPersona", "DeskSnapshot", "load_desk", "desk_snapshot",
    "approve_pending_smtp", "compose_and_queue_smtp", "compose_smtp_draft",
    "list_pending", "queue_draft", "read_ledger", "reject_pending",
]

# The Upwork manager desk is NOT star-exported: it is a channel surface with its own ledger,
# its own gates and a heavier import (yaml + the bridge target table). Reach it explicitly as
# ``from omli.comms import upwork``.
