"""OMLi viz — a read-only observation layer (the Warehouse Control Room).

This package never adds an orchestrator to the core. It *observes* a run: it builds the
real OMLi stack (registry → router → agent + gates → store + event bus), walks the
ingested artifact chain, and exposes the real EventBus emissions for a GUI to render.
The only thing it stubs is the model itself, via the existing provider/adapter seam.
"""

from omli.viz.harness import RunHarness, build_default_harness

__all__ = ["RunHarness", "build_default_harness"]
