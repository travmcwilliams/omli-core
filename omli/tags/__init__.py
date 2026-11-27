"""Tag Registry — the third universal config registry (design: docs/design/tag-registry.md).

Work items reference portfolio tags by ``tag_id``; the vocabulary lives in
``packs/tag_registry.example.yaml`` as DATA, immutable per ``registry_version``
(draft → staging → production → deprecated). Core never names a concrete tag.
Humans tag, the Reflector proposes vocabulary deltas, a human promotes — nothing
auto-tunes (Primitive 5). The deterministic Tag Suggest Gate (Primitive 2) decides
auto-apply / ask / drop per already-approved tag.
"""

from omli.tags.schema import (
    NAMESPACES,
    REGISTRY_STATUSES,
    TAG_STATUSES,
    WORK_ITEM_KINDS,
    AutoApply,
    Tag,
    TagRegistry,
    load_tag_registry,
)

__all__ = [
    "NAMESPACES",
    "REGISTRY_STATUSES",
    "TAG_STATUSES",
    "WORK_ITEM_KINDS",
    "AutoApply",
    "Tag",
    "TagRegistry",
    "load_tag_registry",
]
