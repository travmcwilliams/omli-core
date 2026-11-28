"""Project ingestion — wire real projects into the hub as CanonicalInput roots.

Generic by design (Primitive 1): nothing here names a project. The list of projects
is data (`packs/projects.yaml`); this package only knows how to load that list, scan a
path, and write a CanonicalInput. Run it with `python -m omli.ingest`.
"""

from omli.ingest.ingestor import Ingestor, source_ref_for
from omli.ingest.onboard import (
    OnboardError,
    OnboardResult,
    onboard_project,
    register_project,
)
from omli.ingest.registry import (
    ProjectEntry,
    ProjectRegistry,
    load_project_registry,
)
from omli.ingest.scanner import scan_path

__all__ = [
    "Ingestor",
    "source_ref_for",
    "ProjectEntry",
    "ProjectRegistry",
    "load_project_registry",
    "scan_path",
    "OnboardError",
    "OnboardResult",
    "onboard_project",
    "register_project",
]
