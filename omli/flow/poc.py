"""Local proof-of-concept for the Flow Board.

Seeds two demo flows, writes generated Python under var/flows/generated/,
and can run the simple flow dry-run without external services.

    python -m omli.flow.poc          # seed + codegen + dry-run
    python -m omli.flow.poc --serve  # also print viz URL (start server yourself)
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from omli.flow.codegen import generate_python
from omli.flow.models import FlowEdge, FlowGraph, FlowNode
from omli.flow.store import save_flow

_REPO = Path(__file__).resolve().parents[2]
_GENERATED = _REPO / "var" / "flows" / "generated"
_POC_DATA = _REPO / "var" / "flows" / "poc_data.csv"

POC_SIMPLE_ID = "poc-simple"
POC_BRIDGE_ID = "poc-bridge"


def poc_simple_graph() -> FlowGraph:
    """Runnable without network: start → gates → python steps → end."""
    return FlowGraph(
        id=POC_SIMPLE_ID,
        name="POC — local automation (dry run)",
        version=1,
        notes="Proof-of-concept flow; safe to run offline.",
        nodes=(
            FlowNode("s1", "start", 40, 120, label="Start run"),
            FlowNode("s2", "beacon", 220, 120, label="Announce", params={
                "project": "omli-flow-poc", "action": "simple", "status": "start",
                "detail": "POC simple flow starting",
            }),
            FlowNode("s3", "pre_gate", 400, 120, label="Scope check", params={"check": "scope"}),
            FlowNode("s4", "python_step", 580, 120, label="Touch context", params={
                "code": "ctx['poc'] = 'ok'\nprint('[POC] context primed:', ctx['poc'])",
            }),
            FlowNode("s5", "post_gate", 760, 120, label="Validate", params={"min_confidence": 0.5}),
            FlowNode("s6", "beacon", 940, 120, label="Done beacon", params={
                "project": "omli-flow-poc", "action": "simple", "status": "done",
                "detail": "POC simple flow finished",
            }),
            FlowNode("s7", "end", 1120, 120, label="End"),
        ),
        edges=(
            FlowEdge("e1", "s1", "s2"),
            FlowEdge("e2", "s2", "s3"),
            FlowEdge("e3", "s3", "s4"),
            FlowEdge("e4", "s4", "s5"),
            FlowEdge("e5", "s5", "s6"),
            FlowEdge("e6", "s6", "s7"),
        ),
    )


def poc_bridge_graph(data_ref: str) -> FlowGraph:
    """Design-time bridge automation (codegen references submit_and_process)."""
    return FlowGraph(
        id=POC_BRIDGE_ID,
        name="POC — bridge to external tool",
        version=1,
        notes="Requires data file; set OMLI_FLOW_LIVE=1 to call bridge (default skips).",
        nodes=(
            FlowNode("b1", "start", 40, 320, label="Start"),
            FlowNode("b2", "input", 200, 320, label="Request", params={
                "source_ref": data_ref, "intent": "automl",
            }),
            FlowNode("b3", "pre_gate", 380, 320, label="Pre-gate", params={"check": "scope"}),
            FlowNode("b4", "bridge_tool", 560, 320, label="Call bridge", params={
                "target": "example-tool",
                "intent": "automl",
                "task": "regression",
                "data_ref": data_ref,
            }),
            FlowNode("b5", "post_gate", 740, 320, label="Post-gate", params={"min_confidence": 0.5}),
            FlowNode("b6", "end", 920, 320, label="End"),
        ),
        edges=(
            FlowEdge("e1", "b1", "b2"),
            FlowEdge("e2", "b2", "b3"),
            FlowEdge("e3", "b3", "b4"),
            FlowEdge("e4", "b4", "b5"),
            FlowEdge("e5", "b5", "b6"),
        ),
    )


def _write_poc_csv() -> Path:
    _POC_DATA.parent.mkdir(parents=True, exist_ok=True)
    if not _POC_DATA.exists():
        _POC_DATA.write_text(
            "key,feat_a,feat_b,target\n"
            "AAA,1.0,2.0,0.1\n"
            "BBB,1.2,1.8,0.2\n"
            "CCC,0.9,2.1,0.15\n"
            "DDD,1.1,1.9,0.18\n"
            "EEE,1.3,2.0,0.12\n",
            encoding="utf-8",
        )
    return _POC_DATA


def _wrap_dry_run_bridge(src: str) -> str:
    """Inject dry-run guard around bridge_tool in generated scripts."""
    guard = (
        "import os\n"
        "    _live = os.environ.get('OMLI_FLOW_LIVE', '').lower() in ('1', 'true', 'yes')\n"
    )
    if "import os" not in src:
        src = src.replace(
            "from __future__ import annotations\n\n",
            "from __future__ import annotations\n\nimport os\n",
        )
    lines = src.splitlines()
    out: list[str] = []
    for line in lines:
        if "submit_and_process(" in line and not line.strip().startswith("#"):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}result = None")
            out.append(f"{indent}if _live:")
            out.append(f"{indent}    {line.strip()}")
            continue
        out.append(line)
        if line.strip() == "ctx = dict(ctx or {})":
            out.append("    _live = os.environ.get('OMLI_FLOW_LIVE', '').lower() in ('1', 'true', 'yes')")
    return "\n".join(out) + "\n"


def _make_bootstrap() -> str:
    """Generate sys.path bootstrap that adds the repo root."""
    return (
        "import sys\n"
        "from pathlib import Path\n"
        "_ROOT = Path(__file__).resolve().parents[3]\n"
        "if str(_ROOT) not in sys.path:\n"
        "    sys.path.insert(0, str(_ROOT))\n"
    )


def write_generated(graph: FlowGraph, *, dry_run_bridge: bool = False) -> Path:
    _GENERATED.mkdir(parents=True, exist_ok=True)
    code = generate_python(graph)
    if dry_run_bridge:
        code = _wrap_dry_run_bridge(code)
    # Allow running generated scripts directly:  python var/flows/generated/<id>.py
    bootstrap = _make_bootstrap()
    # Remove any __future__ imports from the generated code and re-add at the top with bootstrap
    lines = code.splitlines(keepends=True)
    future_lines = []
    other_lines = []
    for line in lines:
        if line.strip().startswith("from __future__ import"):
            future_lines.append(line)
        else:
            other_lines.append(line)
    # Reconstruct: __future__ imports first, then bootstrap, then everything else
    if future_lines:
        code = "".join(future_lines) + "\n" + bootstrap + "\n" + "".join(other_lines)
    else:
        code = bootstrap + "\n" + "".join(other_lines)
    path = _GENERATED / f"{graph.id}.py"
    path.write_text(code, encoding="utf-8")
    return path


def seed_poc_flows() -> tuple[str, str]:
    """Persist both POC flows; return (simple_id, bridge_id)."""
    csv_path = _write_poc_csv()
    simple = poc_simple_graph()
    bridge = poc_bridge_graph(str(csv_path.resolve()))
    save_flow(simple)
    save_flow(bridge)
    write_generated(simple)
    write_generated(bridge, dry_run_bridge=True)
    return simple.id, bridge.id


def run_simple_poc() -> dict:
    """Execute the generated simple POC script; return ctx."""
    path = write_generated(poc_simple_graph())
    proc = subprocess.run(
        [sys.executable, str(path)],
        cwd=str(_REPO),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or f"exit {proc.returncode}")
    # Re-import and call run() for ctx (script also ran __main__).
    import importlib.util

    spec = importlib.util.spec_from_file_location("poc_simple_run", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OMLi Flow Board local POC")
    parser.add_argument("--serve", action="store_true", help="Print flowboard URL after seeding")
    parser.add_argument("--no-run", action="store_true", help="Seed/codegen only; skip execution")
    args = parser.parse_args(argv)

    print("OMLi Flow Board — local POC")
    print("=" * 40)

    simple_id, bridge_id = seed_poc_flows()
    print(f"Seeded flows: {simple_id}, {bridge_id}")
    print(f"POC data CSV: {_POC_DATA}")
    print(f"Generated:    {_GENERATED / (simple_id + '.py')}")
    print(f"              {_GENERATED / (bridge_id + '.py')}")

    if not args.no_run:
        print("\nRunning poc-simple (dry run)...")
        ctx = run_simple_poc()
        print(f"Returned ctx: {ctx}")

    print("\nNext steps:")
    print("  1. python -m omli.viz")
    print("  2. Open http://127.0.0.1:8077/flowboard")
    print("  3. Click 'Load POC' → edit → Save → → Python")
    print("  4. Bridge POC: set OMLI_FLOW_LIVE=1 before running poc-bridge.py (optional)")

    if args.serve:
        print("\nStarting viz server (Ctrl+C to stop)...")
        try:
            subprocess.run([sys.executable, "-m", "omli.viz"], check=False)
        except KeyboardInterrupt:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())