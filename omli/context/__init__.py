"""Context sync — the hub's passive, pull-based context distribution.

Discovery (ingest) says *what projects exist*; telemetry says *what they're doing*; this
package does the third job: *what a project should know while being built*. The hub holds
`context/base.md` + `context/projects/<name>.md`; `aimli sync` pulls the composed result
into `<project>/.aimli/context.md` on connect. Nothing stays running — the CLI wakes,
writes, and exits, like `git pull` against a local remote.
"""

from omli.context.composer import ComposedContext, compose, hub_root
from omli.context.library import (
    DocumentNotFound,
    LibraryEntry,
    list_documents,
    read_document,
)
from omli.context.sync import (
    InitResult,
    SyncResult,
    active_entries,
    init_entry,
    load_registry,
    resolve_entry,
    sync_entry,
)

__all__ = [
    "ComposedContext",
    "compose",
    "hub_root",
    "LibraryEntry",
    "DocumentNotFound",
    "list_documents",
    "read_document",
    "SyncResult",
    "InitResult",
    "sync_entry",
    "init_entry",
    "resolve_entry",
    "load_registry",
    "active_entries",
]
