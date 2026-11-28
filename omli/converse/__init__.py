"""Persistence for the cross-project conversation tool.

The conversation ENGINE lives in omli.viz.converse (streams grok turns over SSE).
This package is its history layer: an immutable record + a JSON store, so completed
conversations survive a page reload and surface in the tool's history panel.

Public surface:
    ConversationRecord / ConvMessage      -> the immutable transcript model
    save_conversation / load_conversation / list_conversations
    make_conversation_id(a, b, created_at) -> a safe, sortable id
"""

from omli.converse.models import ConversationRecord, ConvMessage
from omli.converse.store import (
    list_conversations,
    load_conversation,
    make_conversation_id,
    save_conversation,
)

__all__ = [
    "ConversationRecord",
    "ConvMessage",
    "save_conversation",
    "load_conversation",
    "list_conversations",
    "make_conversation_id",
]
