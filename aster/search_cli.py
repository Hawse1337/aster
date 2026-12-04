"""Command-line entry points for the existing guarded optimisation workflow."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import json
from pathlib import Path

from .approved_builder import ApprovedBuilderConfig
from .opt_workflow import (OPTIMIZERS, SCREENING_STRATEGIES, OptimizationPlan,
                           WorkflowGateError, WorkflowRunner, load_plan)
from .optimization_gate import write_json_atomic
from .parametric.registry import get_case
from .workflow_screening import compile_space, preview_screening
from .workflow_space import effective_case


def cli(parser):
    commands = parser.add_subparsers(dest="search_command", required=True)
    init = commands.add_parser("init", help="write a search plan for a registered case")
    init.add_argument("--case", required=True)
    init.add_argument("--out", type=Path, required=True)
    init.add_argument("--screening", choices=sorted(SCREENING_STRATEGIES), default="stratified_maximin")
    init.add_argument("--optimizer", choices=sorted(OPTIMIZERS), default="auto")
    for name, description in (
        ("preflight", "inspect geometry coverage and the first proposed batch offline"),
        ("baseline", "register an existing baseline run for this campaign"),
        ("screen", "evaluate screening candidates through an approved builder"),
        ("refine", "evaluate follow-up designs using the configured optimizer"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("--plan", required=True, type=Path)
        if name == "preflight":
            command.add_argument("--out", type=Path, help="write the JSON coverage report here")
        else:
            command.add_argument("--config", required=True, type=Path, help="ApprovedBuilderConfig JSON")
        if name == "baseline":
            command.add_argument("--run-id", required=True)
            command.add_argument("--baseline-dir", type=Path, help="campaign containing the original run")
        else:
            command.add_argument("--seed", type=int, default=0)
        if name in {"screen", "preflight"}:
            command.add_argument("--candidates", type=Path, help="explicit candidate parameter dictionaries as a JSON list")
        if name == "refine":
            command.add_argument("--pop-size", type=int)
            command.add_argument("--generations", type=int)


def _config(path):
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict):
        raise ValueError("config must be an ApprovedBuilderConfig object")
    for name in ("project_path", "campaign_dir", "outdir_root"):
        if not isinstance(values.get(name), str) or not values[name].strip():
            raise ValueError(f"missing config.{name}")
        values[name] = str((path.parent / values[name]).resolve())
    config = ApprovedBuilderConfig(**values)
    if (config.pid is None) == (config.port is None):
        raise ValueError("config needs exactly one AEDT PID or gRPC port")
    target = config.port if config.port is not None else config.pid
    if type(target) is not int or target < 1 or (config.port and target > 65535):
        raise ValueError("invalid AEDT PID or gRPC port")
    if not Path(config.project_path).is_file():
        raise ValueError("config.project_path does not point to a file")
    return config


def _guard_bridge():
    from .bridge import OpenedStdioBridge
    from .config import load

    env = load()
    if not env.guard_repo or not env.venv_python:
        raise ValueError("set Aster's guard_repo and venv_python before running an AEDT stage")
    server = env.guard_repo / "mcp_server.py"
    if not server.is_file() or not env.venv_python.is_file():
        raise ValueError("configured guard server or its interpreter does not exist")
    child_env = {"AEDT_GUARD_ENFORCE": "1", "AEDT_MCP_ALLOW_UNMANAGED": "0",
                 "AEDT_ALLOW_UNGUARDED": "0", "AEDT_MCP_ALLOW_ARBITRARY_CODE": "0"}
    if env.guard_state_dir:
        child_env["AEDT_MCP_STATE_DIR"] = str(env.guard_state_dir)
    if env.aedt_version:
        child_env["AEDT_VERSION"] = env.aedt_version
    if env.aedt_exe:
        child_env["AEDT_INSTALL_DIR"] = str(env.aedt_exe.parent)
    return OpenedStdioBridge(command=str(env.venv_python), args=["-B", str(server)], env=child_env)


def _inputs(args):
    if args.candidates is None:
        return None
    supplied = json.loads(args.candidates.read_text(encoding="utf-8-sig"))
    if not isinstance(supplied, list) or not all(isinstance(point, dict) for point in supplied):
        raise ValueError("candidates must be a JSON list of parameter objects")
    return supplied


def _stage(args, case, model, plan):
    config = _config(args.config)
    if args.search_command == "baseline":
        runner = WorkflowRunner(case, config, plan, model=model)
        artifacts = {"campaign_dir": str(args.baseline_dir.resolve())} if args.baseline_dir else {}
        registration = runner.record_baseline(args.run_id, artifacts)
        return {"kind": "baseline_reference", **registration}, 0

    with closing(_guard_bridge()) as bridge:
        runner = WorkflowRunner(case, config, plan, model=model, bridge=bridge)
        if args.search_command == "screen":
            stage = runner.run_screening(seed=args.seed, candidates=_inputs(args))
        else:
            stage = runner.run_search(seed=args.seed, pop_size=args.pop_size, generations=args.generations)
    manifest = json.loads(Path(stage["manifest"]).read_text(encoding="utf-8"))
    counts = Counter(row.get("status", "UNKNOWN") for row in manifest["runs"])
    passed = bool(json.loads(Path(stage["gate"]).read_text(encoding="utf-8")).get("passed"))
    return {"kind": "guarded_stage", "outcomes": dict(counts), "stage_gate_passed": passed, **stage}, int(not passed)


def run_cli(args):
    if args.search_command == "init":
        case = get_case(args.case).build_case()
        plan = OptimizationPlan(case_id=case.case_id)
        plan.strategy.update(screening=args.screening, optimizer=args.optimizer)
        plan.validate(case)
        if args.out.exists():
            raise ValueError(f"plan already exists: {args.out}")
        write_json_atomic(args.out, plan.to_dict())
        report, code = {"kind": "plan", "plan": str(args.out), "solver_calls": 0}, 0
    else:
        plan = load_plan(args.plan)
        registration = get_case(plan.case_id)
        case = registration.build_case()
        model = registration.build_model() if registration.model_factory else None
        plan.validate(case)
        if args.search_command == "preflight":
            bounded = effective_case(case, plan)
            preview = preview_screening(bounded, plan, compile_space(bounded, plan, model),
                                        candidates=_inputs(args), seed=args.seed)
            report, code = {"kind": "candidate_proposal", **preview}, int(not preview["selected"])
            if args.out:
                if args.out.resolve() == args.plan.resolve():
                    raise ValueError("choose a preflight report path distinct from the plan")
                write_json_atomic(args.out, report)
        else:
            try:
                report, code = _stage(args, case, model, plan)
            except WorkflowGateError as exc:
                raise ValueError(str(exc)) from exc
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return code
