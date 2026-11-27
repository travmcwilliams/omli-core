"""Project dossier generator — one command, a full document suite per project.

For any ingested project, produce an SRS, project plan, test plan, sustainment plan,
CI/CD pipeline, OMLi context requirements, a native PowerPoint deck, a business/market
analysis, an announcement blog post, and branding suggestions — all derived from OMLi's
own knowledge of the project, model-enriched when a model is reachable and complete
deterministically when it is not. Output lands under the hub at ``var/dossiers/<id>/``.

    python -m omli.dossier --project <id>
    python -m omli.dossier --all [--offline]
"""

from __future__ import annotations

from omli.dossier.generate import (
    DossierResult,
    dossier_dir,
    generate_all,
    generate_dossier,
)
from omli.dossier.sources import NoInputError, ProjectFacts, gather_facts

__all__ = [
    "DossierResult",
    "NoInputError",
    "ProjectFacts",
    "dossier_dir",
    "gather_facts",
    "generate_all",
    "generate_dossier",
]
