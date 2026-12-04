# -*- coding: utf-8 -*-
"""Standard optimisation workflow: plan -> baseline -> screening -> search -> gate.

The runner does not let an agent improvise the whole loop.  It owns the stage
state machine and calls aster's existing components:

* ``plan_doe`` / ``ParamSpace`` for screening candidates;
* ``ApprovedBuilderExecutor`` + ``run_approved_campaign`` for guard-backed
  evaluation;
* ``optimizer.nsga2`` / ``nsga3`` for multi-objective search;
* ``optimization_gate`` for completion evidence.

The plan is deliberately small and machine-checkable.  An agent may choose the
route/strategy, but cannot mark a stage complete without the required artifacts.
"""
from __future__ import annotations

import dataclasses
from contextlib import closing
from functools import wraps
import hashlib
import os
import sqlite3
import json
import math
from importlib import import_module
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

from .approved_builder import (
    ApprovedBuilderConfig,
    ApprovedBuilderExecutor,
    run_approved_campaign,
)
from .core import CaseSpec
from .design_history import is_real_run
from .optimize import Evaluation, requirement_value
from .workflow_space import effective_case
from .workflow_screening import (
    ADAPTIVE_SCREENERS, COVERAGE_SCREENERS, compile_space, grid_points, preview_screening,
    screening_batch_size, validate_screen_options,
)
from .optimization_gate import (
    campaign_gate,
    new_manifest,
    record_run,
    write_manifest,
    write_json_atomic,
)

STAGES = ("definition", "baseline", "screening", "search", "acceptance", "delivery")
ROUTES = {"standard", "structural_search", "exploratory"}
PORTFOLIO = {"auto", "moead", "qlognehvi", "qlognparego", "multi_trust_region"}
OPTIMIZERS = {"nsga2", "nsga3", "none", *PORTFOLIO}
SCREENING_STRATEGIES = {"lhs", "grid", *COVERAGE_SCREENERS}


class WorkflowError(ValueError):
    pass


class WorkflowGateError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic(path: Path, payload: Mapping[str, Any]) -> None:
    write_json_atomic(path, dict(payload))


def _file_sha256(path: str | Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def _approved_builder_sha256(builder_id: str) -> str | None:
    """Read the operator's current approval identity without importing its venv."""
    from .config import load

    registry = os.environ.get("AEDT_GUARD_BUILDERS")
    if not registry:
        guard = load().guard_repo
        registry = str(guard / "builders.local.json") if guard else ""
    try:
        entry = json.loads(Path(registry).read_text(encoding="utf-8"))["builders"][builder_id]
        approved = entry["sha256"]
        script = entry["script"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return approved if isinstance(approved, str) and _file_sha256(script) == approved else None


def _restore_evaluation(row, case):
    return Evaluation(
        candidate_id=row["candidate_id"], family_id=row.get("family_id", case.family.family_id),
        params=dict(row["params"]), metrics=dict(row.get("metrics") or {}),
        feasible=row.get("feasible") is True, violations=dict(row.get("violations") or {}),
        total_violation=float(row.get("total_violation", sum((row.get("violations") or {}).values()))),
        run_id=row.get("run_id"), status=row.get("status", ""), origin=dict(row.get("origin") or {}),
    )


def _serialized(method):
    """One writer per campaign, including the time spent outside Python in the solver."""
    @wraps(method)
    def invoke(self, *args, **kwargs):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.state_path.with_suffix(".lock.sqlite")
        with closing(sqlite3.connect(lock, timeout=0)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise WorkflowGateError(f"cannot acquire workflow lock: {exc}") from exc
            self.state = self._load_state()
            if self.state.get("in_flight"):
                raise WorkflowGateError(f"interrupted {self.state['in_flight']} stage: reconcile its submitted runs before retry")
            return method(self, *args, **kwargs)
    return invoke


@dataclass
class OptimizationPlan:
    case_id: str
    route: str = "structural_search"
    stage: str = "definition"
    strategy: dict[str, str] = field(default_factory=lambda: {
        "screening": "lhs",
        "optimizer": "nsga2",
        "verification": "full_model",
    })
    budget: dict[str, int] = field(default_factory=lambda: {
        "screening_candidates": 8,
        "optimizer_evaluations": 24,
        "full_model_runs": 4,
    })
    parameter_space: dict[str, dict[str, Any]] = field(default_factory=dict)
    objectives: list[dict[str, Any]] = field(default_factory=list)
    constraints: list[dict[str, Any]] = field(default_factory=list)
    required_artifacts: dict[str, list[str]] = field(default_factory=lambda: {
        "baseline": ["baseline_run_id"],
        "screening": ["campaign_dir", "manifest", "gate"],
        "search": ["archive", "manifest", "gate"],
        "acceptance": ["acceptance_report"],
        "delivery": ["report"],
    })
    notes: str = ""
    schema_version: int = 1
    verification_profile: dict[str, Any] = field(default_factory=dict)
    design_space: dict[str, Any] = field(default_factory=dict)
    screening_options: dict[str, Any] = field(default_factory=dict)
    search_options: dict[str, Any] = field(default_factory=dict)
    evaluation_protocols: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OptimizationPlan":
        known = {field.name for field in dataclasses.fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise WorkflowError("unknown plan fields: %s" % ", ".join(unknown))
        return cls(**dict(data))

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def validate(self, case: CaseSpec | None = None) -> "OptimizationPlan":
        if self.schema_version != 1:
            raise WorkflowError("unsupported plan schema_version %r" % self.schema_version)
        if not self.case_id:
            raise WorkflowError("case_id is required")
        if self.route not in ROUTES:
            raise WorkflowError("route must be one of %s" % sorted(ROUTES))
        if self.stage not in STAGES:
            raise WorkflowError("stage must be one of %s" % list(STAGES))
        if not isinstance(self.strategy, dict):
            raise WorkflowError("strategy must be an object")
        if str(self.strategy.get("screening") or "") not in SCREENING_STRATEGIES:
            raise WorkflowError("strategy.screening must be one of %s" % sorted(SCREENING_STRATEGIES))
        if str(self.strategy.get("optimizer") or "") not in OPTIMIZERS:
            raise WorkflowError("strategy.optimizer must be one of %s" % sorted(OPTIMIZERS))
        if not isinstance(self.budget, dict) or set(self.budget) - {"screening_candidates", "optimizer_evaluations", "full_model_runs"}:
            raise WorkflowError("unknown or invalid plan budget")
        for key, value in self.budget.items():
            if type(value) is not int or value < 0:
                raise WorkflowError("budget.%s must be a non-negative integer" % key)
        if not isinstance(self.parameter_space, dict):
            raise WorkflowError("parameter_space must be an object")
        if not isinstance(self.design_space, dict) or not isinstance(self.search_options, dict):
            raise WorkflowError("design_space and search_options must be objects")
        if self.search_options and self.strategy["optimizer"] not in PORTFOLIO:
            raise WorkflowError("search_options requires a portfolio optimizer")
        if not isinstance(self.evaluation_protocols, dict) or (self.evaluation_protocols and (
            set(self.evaluation_protocols) != {"screening", "search"}
            or any(not isinstance(v, str) or not v.strip() for v in self.evaluation_protocols.values())
        )):
            raise WorkflowError("evaluation_protocols must identify both screening and search recipes")
        try:
            validate_screen_options(self)
        except ValueError as exc:
            raise WorkflowError(str(exc)) from exc
        if not isinstance(self.objectives, list) or not isinstance(self.constraints, list):
            raise WorkflowError("objectives and constraints must be lists")
        if (not isinstance(self.required_artifacts, dict) or set(self.required_artifacts) - set(STAGES[1:])
                or any(not isinstance(names, list) or not all(isinstance(n, str) and n for n in names)
                       for names in self.required_artifacts.values())):
            raise WorkflowError("required_artifacts must map stages to lists of artifact names")
        if case is not None:
            if case.case_id != self.case_id:
                raise WorkflowError("plan case_id %r != case %r" % (self.case_id, case.case_id))
            try:
                bounded = effective_case(case, self)
                if self.design_space:
                    compile_space(bounded, self)
                if self.strategy["optimizer"] in PORTFOLIO:
                    from .optimizer.portfolio import validate_portfolio
                    validate_portfolio(bounded, self.strategy["optimizer"], self.search_options, check_backend=False)
                if self.verification_profile:
                    from .workflow_evidence import validate_verification
                    validate_verification(self.verification_profile, case)
            except (ValueError, TypeError, ImportError, RuntimeError) as exc:
                raise WorkflowError(str(exc)) from exc
        return self


def load_plan(path: str | Path, case: CaseSpec | None = None) -> OptimizationPlan:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkflowError("cannot read optimization plan: %s" % exc) from exc
    if not isinstance(data, dict):
        raise WorkflowError("optimization plan must be a JSON object")
    return OptimizationPlan.from_dict(data).validate(case)


def save_plan(path: str | Path, plan: OptimizationPlan) -> Path:
    target = Path(path)
    _atomic(target, plan.to_dict())
    return target


class WorkflowRunner:
    """Own the stage state machine for one case/campaign."""

    def __init__(
        self,
        case: CaseSpec,
        config: ApprovedBuilderConfig,
        plan: OptimizationPlan | Mapping[str, Any],
        *,
        bridge: Any = None,
        state_path: str | Path | None = None,
        native_checks: Mapping[str, Any] | None = None,
        executor_factory: Callable[[CaseSpec, ApprovedBuilderConfig], Any] | None = None,
        model=None,
    ):
        self.config = config
        self.executor_factory = executor_factory
        self.plan = plan if isinstance(plan, OptimizationPlan) else OptimizationPlan.from_dict(plan)
        self.plan.validate(case)
        self.case = effective_case(case, self.plan)
        self.search_space = compile_space(self.case, self.plan, model)
        self.use_design_checks = bool(self.plan.design_space or model is not None)
        self.bridge = bridge
        self.native_checks = dict(native_checks or {})
        self.state_path = Path(state_path or Path(config.campaign_dir) / "optimization_workflow.json")
        self.state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise WorkflowError("existing workflow state is unreadable") from exc
            if not isinstance(data, dict) or not isinstance(data.get("artifacts"), dict):
                raise WorkflowError("invalid existing workflow state")
            saved_plan = OptimizationPlan.from_dict(data.get("plan") or {})
            if json.dumps(saved_plan.to_dict(), sort_keys=True) != json.dumps(self.plan.to_dict(), sort_keys=True):
                raise WorkflowError("existing workflow uses a different plan; use a new campaign revision")
            if data.get("binding") is not None and data["binding"] != self._binding():
                raise WorkflowError("campaign configuration differs from the saved workflow")
            return data
        return {
            "plan": self.plan.to_dict(),
            "stage": "definition",
            "started_at": _now(),
            "updated_at": _now(),
            "artifacts": {},
            "history": [],
            "deviations": [],
        }

    def _save(self) -> None:
        self.state["binding"] = self._binding()
        self.state["plan"] = self.plan.to_dict()
        self.state["updated_at"] = _now()
        _atomic(self.state_path, self.state)

    def _binding(self):
        return {"campaign_id": self.config.campaign_id, "builder_id": self.config.builder_id,
                "project": str(Path(self.config.project_path).resolve()), "design": self.config.design,
                "param_map": self.config.param_map, "outdir": str(Path(self.config.outdir_root).resolve()),
                "spec": hashlib.sha256(json.dumps(self.case.to_spec(), sort_keys=True).encode()).hexdigest()}

    def _source_identity(self):
        return {"project_sha256": _file_sha256(self.config.project_path),
                "builder_sha256": _approved_builder_sha256(self.config.builder_id)}

    def _measured(self, row):
        return (row.get("status") == "COMPLETED" and isinstance(row.get("run_id"), str)
                and bool(row["run_id"].strip()) and is_real_run(row)
                and is_real_run(row.get("origin") or {})
                and all(type(value := requirement_value(row.get("metrics") or {}, requirement)) in (int, float)
                        and math.isfinite(value)
                        for requirement in (*self.case.constraints, *self.case.objectives)))

    def _can_reuse_screening(self, screening, rows, current=None):
        saved = screening.get("source_identity") or {}
        if current is None:
            current = self._source_identity()
        if not all(saved.values()) or saved != current:
            return False
        for row in rows:
            if not self._measured(row):
                continue
            guard = (row.get("origin") or {}).get("guard_result") or {}
            if guard.get("script_sha256") != saved["builder_sha256"]:
                return False
            if guard.get("project_sha256") not in (None, saved["project_sha256"]):
                return False
        return True

    def _start_solve_stage(self, name):
        existing = self.state["artifacts"].get(name)
        if existing and not existing.get("pending_approval"):
            raise WorkflowGateError(f"{name} has already run in this campaign")
        self.state["in_flight"] = name
        self._save()

    def _make_executor(self, config: ApprovedBuilderConfig) -> Any:
        if self.executor_factory is None:
            return None
        return self.executor_factory(self.case, config)

    def _require(self, key: str) -> Any:
        value = (self.state.get("artifacts") or {}).get(key)
        if not value:
            raise WorkflowGateError("stage gate: missing artifact %r" % key)
        for name in self.plan.required_artifacts.get(key, []):
            if not self._has_artifact(key, name, value):
                raise WorkflowGateError(f"stage gate: missing {key} artifact {name}")
        return value

    @_serialized
    def record_baseline(self, run_id: str, artifacts: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise WorkflowError("baseline run_id is required")
        if self.state["artifacts"].get("screening"):
            raise WorkflowGateError("cannot replace baseline after screening")
        self.state["artifacts"]["baseline"] = {
            "run_id": run_id,
            "artifacts": dict(artifacts or {}),
            "recorded_at": _now(),
        }
        self.state["stage"] = "baseline"
        self.state["history"].append({"stage": "baseline", "run_id": run_id, "at": _now()})
        self._save()
        return self.state["artifacts"]["baseline"]

    @_serialized
    def deviation(self, reason: str, *, stage: str | None = None) -> None:
        if not reason.strip():
            raise WorkflowError("deviation reason is required")
        self.state["deviations"].append({"stage": stage or self.state["stage"], "reason": reason, "at": _now()})
        self._save()

    def _grid_points(self, *, max_candidates: int = 64) -> list[dict[str, Any]]:
        return grid_points(self.case, self.plan, max_candidates=max_candidates)

    def preview_screening(self, *, candidates=None, seed=0):
        return preview_screening(self.case, self.plan, self.search_space, candidates=candidates, seed=seed)

    @_serialized
    def run_screening(
        self,
        *,
        candidates: Iterable[Mapping[str, Any]] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        self._require("baseline")
        count = self.plan.budget.get("screening_candidates", 8)
        strategy = self.plan.strategy["screening"]
        seed = 0 if seed is None else int(seed)
        prior = self.state["artifacts"].get("screening")
        resuming = bool(prior and prior.get("pending_approval"))
        if prior and not resuming:
            raise WorkflowGateError("screening has already run in this campaign")
        if resuming:
            if candidates is not None:
                raise WorkflowError("approval retry uses the saved candidate queue")
            previous = json.loads(Path(prior["manifest"]).read_text(encoding="utf-8"))
            prior_completed = [row for row in previous["runs"] if self._measured(row)]
            if prior_completed and (not all((prior.get("source_identity") or {}).values())
                                    or prior.get("source_identity") != self._source_identity()):
                raise WorkflowGateError("project or approved Builder changed after completed screening; use a new campaign revision")
            preview = json.loads(Path(prior["preflight"]).read_text(encoding="utf-8"))
            points = []
            rounds = list(prior["selection_rounds"])
            adaptive = prior["adaptive"]
            screening_budget = prior["budget"]
        else:
            try:
                preview = self.preview_screening(candidates=candidates, seed=seed)
            except (TypeError, ValueError) as exc:
                raise WorkflowError(str(exc)) from exc
            points = preview["selected"]
            if not points:
                raise WorkflowError(f"screening produced no candidates: {preview['selection'] or preview['coverage']}")
            adaptive = candidates is None and strategy in ADAPTIVE_SCREENERS
            rounds = [preview["selection"]]
            screening_budget = count if adaptive else len(points)

        def next_batch(rows, remaining):
            from .coverage_search import propose_next
            batch, diagnostics = propose_next(
                self.case, self.search_space, rows,
                min(remaining, screening_batch_size(self.plan)), seed=seed + len(rounds),
                method=strategy, pool_size=self.plan.screening_options.get("pool_size"),
            )
            rounds.append(diagnostics)
            return batch

        screening_config = replace(
            self.config,
            campaign_dir=str(Path(self.config.campaign_dir) / "screening"),
            outdir_root=str(Path(self.config.outdir_root) / "screening"),
        )
        if not resuming:
            _atomic(Path(screening_config.campaign_dir) / "preflight.json", preview)
        source_identity = self._source_identity()
        self._start_solve_stage("screening")
        result = run_approved_campaign(
            self.case,
            screening_config,
            budget=screening_budget,
            next_batch=next_batch if adaptive else None,
            candidates=None if resuming else points,
            bridge=self.bridge,
            require_acceptance=False,
            executor=self._make_executor(screening_config),
            resume=resuming,
        )
        campaign_manifest = result.get("manifest") or {}
        completed_identity = self._source_identity()
        artifact = {
            "campaign_dir": str(screening_config.campaign_dir),
            "manifest": str(Path(screening_config.campaign_dir) / "optimization_manifest.json"),
            "gate": str(Path(screening_config.campaign_dir) / "optimization_gate.json"),
            "candidates": [r["params"] for r in campaign_manifest.get("runs", [])],
            "preflight": str(Path(screening_config.campaign_dir) / "preflight.json"),
            "selection_rounds": rounds,
            "adaptive": adaptive,
            "budget": screening_budget,
            "pending_approval": campaign_manifest.get("status") == "waiting_for_approval",
            "source_identity": source_identity if source_identity == completed_identity else {},
            "source_changed_during_stage": source_identity != completed_identity,
            "front_size": len(campaign_manifest.get("pareto") or []),
            "evaluations": len(campaign_manifest.get("runs") or []),
            "result": {
                "gate": result.get("gate"),
                "status": campaign_manifest.get("status"),
            },
            "recorded_at": _now(),
        }
        measured_rows = campaign_manifest.get("runs", [])
        coverage_enabled = (strategy in COVERAGE_SCREENERS or self.use_design_checks
                            or "promotion_count" in self.plan.screening_options)
        if coverage_enabled:
            from .coverage_search import promote
            limit = self.plan.screening_options.get("promotion_count", max(1, (count + 1) // 2))
            seeds, artifact["promotion"] = promote(self.case, self.search_space, measured_rows, limit)
        else:
            from .optimize import requirement_value
            seeds = [r["params"] for r in campaign_manifest.get("pareto", []) if
                     r.get("status") == "COMPLETED" and r.get("feasible") is True and r.get("run_id")]
            if not seeds:
                measures = [*self.case.constraints, *self.case.objectives]
                completed = [r for r in measured_rows if r.get("status") == "COMPLETED" and r.get("run_id")
                             and all(requirement_value(r["metrics"], m) is not None for m in measures)]
                completed.sort(key=lambda r: sum(r.get("violations", {}).values()))
                seeds = [r["params"] for r in completed]
        artifact["coverage"] = self.search_space.audit(artifact["candidates"])[1]
        artifact["search_seeds"] = seeds
        self.state.pop("in_flight", None)
        self.state["artifacts"]["screening"] = artifact
        self.state["stage"] = "screening"
        self.state["history"].append({"stage": "screening", "candidates": len(measured_rows), "at": _now()})
        self._save()
        return artifact

    @_serialized
    def run_search(
        self,
        *,
        pop_size: int | None = None,
        generations: int | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        screening = self._require("screening")
        optimizer = str(self.plan.strategy.get("optimizer") or "nsga2").lower()
        budget = self.plan.budget.get("optimizer_evaluations", 24)
        if not budget or optimizer == "none":
            raise WorkflowError("search disabled by plan optimizer or zero evaluation budget")
        if not self._process_gate("screening"):
            raise WorkflowGateError("screening has no verified completed measurement; inspect its outcome")
        prior = self.state["artifacts"].get("search")
        resuming = bool(prior and prior.get("pending_approval"))
        if prior and not resuming:
            raise WorkflowGateError("search has already run in this campaign")
        population = 8 if pop_size is None else pop_size
        rounds = 4 if generations is None else generations
        if type(population) is not int or population < 2 or type(rounds) is not int or rounds < 1:
            raise WorkflowError("search requires population >= 2 and generations >= 1")
        source_identity = self._source_identity()
        screened_rows = json.loads(Path(screening["manifest"]).read_text(encoding="utf-8"))["runs"]
        protocols = self.plan.evaluation_protocols
        same_protocol = (protocols["screening"] == protocols["search"] if protocols else
                         self.executor_factory is None)
        same_protocol = same_protocol and self._can_reuse_screening(screening, screened_rows, source_identity)
        previous = json.loads(Path(prior["manifest"]).read_text(encoding="utf-8")) if resuming else None
        prior_rows = previous["runs"] if previous else []
        if (any(self._measured(row) for row in prior_rows)
                and (not all((prior.get("source_identity") or {}).values())
                     or prior.get("source_identity") != source_identity)):
            raise WorkflowGateError("project or approved Builder changed after completed search; use a new campaign revision")
        prior_pending = list(previous.get("pending_candidates") or []) if previous else []
        prior_charged = sum(row.get("status") != "APPROVAL_REQUIRED" for row in prior_rows)
        if optimizer in PORTFOLIO:
            from .optimizer.portfolio import run_portfolio, validate_portfolio
            try:
                validate_portfolio(self.case, optimizer, self.plan.search_options)
            except (ValueError, ImportError, RuntimeError) as exc:
                raise WorkflowError(str(exc)) from exc
            runner = run_portfolio
            extra = {"method": optimizer, "space": self.search_space, "options": self.plan.search_options,
                     "initial_entries": [*(row for row in screened_rows if same_protocol and self._measured(row)),
                                         *(row for row in prior_rows if row.get("status") != "APPROVAL_REQUIRED")]}
        else:
            try:
                import_module(f"pymoo.algorithms.moo.{optimizer}")
                import_module("pymoo.optimize")
                from .optimizer.nsga2 import run_nsga2
                from .optimizer.nsga3 import run_nsga3
            except ImportError as exc:
                raise WorkflowError("pymoo optimizer modules are unavailable: %s" % exc) from exc
            runner = run_nsga2 if optimizer == "nsga2" else run_nsga3
            extra = {"space": self.search_space} if self.use_design_checks else {}
        search_config = replace(
            self.config,
            campaign_dir=str(Path(self.config.campaign_dir) / "search"),
            outdir_root=str(Path(self.config.outdir_root) / "search"),
        )
        executor = self._make_executor(search_config) or ApprovedBuilderExecutor(
            self.case, search_config, bridge=self.bridge
        )
        campaign_dir = Path(search_config.campaign_dir)
        manifest = previous if previous else new_manifest(
            campaign_id=search_config.campaign_id, optimizer="aster", case_id=self.case.case_id,
            builder_id=search_config.builder_id, campaign_dir=campaign_dir, source="aster",
        )
        if previous and previous.get("search_budget") != budget:
            raise WorkflowGateError("saved search budget differs from the plan")
        manifest["search_budget"] = budget
        if self._source_identity() != source_identity:
            raise WorkflowGateError("project or approved Builder changed while preparing search; retry before submission")
        cached = {row["candidate_id"]: _restore_evaluation(row, self.case)
                  for row in prior_rows if row.get("status") != "APPROVAL_REQUIRED" and row.get("candidate_id")}
        charged = prior_charged

        def evaluate(candidate):
            nonlocal charged
            if candidate.candidate_id in cached:
                return cached[candidate.candidate_id]
            if charged >= budget:
                return Evaluation(candidate.candidate_id, candidate.family_id, candidate.params,
                                  feasible=False, total_violation=1e3, status="BUDGET_EXHAUSTED")
            if self._source_identity() != source_identity:
                raise WorkflowGateError("project or approved Builder changed during search; reconcile submitted runs")
            if not self.state.get("in_flight"):
                self._start_solve_stage("search")
            manifest["pending_candidate_id"] = candidate.candidate_id
            manifest["pending_candidate_params"] = candidate.params
            write_manifest(campaign_dir, manifest)
            entry = executor.evaluate(candidate)
            record_run(manifest, dataclasses.asdict(entry))
            manifest.pop("pending_candidate_id", None)
            manifest.pop("pending_candidate_params", None)
            if entry.status != "APPROVAL_REQUIRED":
                charged += 1
                cached[candidate.candidate_id] = entry
            write_manifest(campaign_dir, manifest)
            return entry

        try:
            still_pending = []
            retried = []
            for params in prior_pending:
                candidate = self.case.make_candidate(params)
                entry = evaluate(candidate)
                if entry.status == "APPROVAL_REQUIRED":
                    still_pending.append(params)
                else:
                    retried.append(dataclasses.asdict(entry))
            if still_pending:
                result = {"entries": [], "evaluations": 0, "actual_methods": [],
                          "reused_screening": 0, "termination_reason": "waiting_for_approval"}
            else:
                if optimizer in PORTFOLIO:
                    extra["initial_entries"].extend(retried)
                result = runner(
                    self.case,
                    SimpleNamespace(evaluate=evaluate),
                    pop_size=population,
                    generations=rounds,
                    initial_params=screening.get("search_seeds", []),
                    seed=0 if seed is None else int(seed),
                    budget=budget - charged if optimizer in PORTFOLIO else budget,
                    **extra,
                )
        except RuntimeError as exc:
            raise WorkflowError(str(exc)) from exc
        entries = list(result.get("entries") or [])
        enriched = {entry.candidate_id: dataclasses.asdict(entry) for entry in entries}
        for index, row in enumerate(manifest["runs"]):
            if row.get("candidate_id") in enriched and row.get("status") != "APPROVAL_REQUIRED":
                manifest["runs"][index] = enriched[row["candidate_id"]]
        latest = {row["candidate_id"]: row for row in manifest["runs"] if row.get("candidate_id")}
        manifest["pending_candidates"] = [row["params"] for row in latest.values()
                                          if row.get("status") == "APPROVAL_REQUIRED"]
        completed = [row for row in latest.values() if self._measured(row)]
        front = [dataclasses.asdict(entry) for entry in self._front(
            _restore_evaluation(row, self.case) for row in completed)]
        reusable = [row for row in screened_rows if self._measured(row)] if same_protocol else []
        exhausted = (optimizer in PORTFOLIO and charged == 0 and not completed and not manifest["pending_candidates"]
                     and bool(reusable) and self.search_space.exhausted(row["params"] for row in reusable))
        manifest["exhausted_from_screening"] = exhausted
        manifest["pareto"] = front
        manifest["acceptance"] = {
            "passed": any(row.get("feasible") is True for row in [*completed, *(reusable if exhausted else ())]),
            "source": "local_constraints",
            "feasible_runs": sum(row.get("feasible") is True for row in [*completed, *(reusable if exhausted else ())]),
            "total_runs": len(manifest["runs"]),
        }
        manifest["status"] = ("waiting_for_approval" if manifest["pending_candidates"] else
                              "completed" if completed or exhausted else "failed")
        write_manifest(campaign_dir, manifest)
        gate = campaign_gate(
            campaign_dir,
            require_optimizer=True,
            min_completed_runs=0 if exhausted else 1,
            require_pareto=False,
            require_acceptance=False,
        )
        manifest["gate"] = gate
        write_manifest(campaign_dir, manifest)
        archive = campaign_dir / ("search_archive.json" if optimizer in PORTFOLIO else "nsga_archive.json")
        methods = result.get("actual_methods", [optimizer])
        reused = len([row for row in reusable if row["candidate_id"] in set(result.get("screening_candidate_ids", []))])
        provenance = {k: result[k] for k in ("method_counts", "screening_run_ids", "termination_reason")
                      if k in result}
        if optimizer in PORTFOLIO:
            provenance.update(same_evaluation_protocol=same_protocol, evaluation_protocols=self.plan.evaluation_protocols)
            accepted_screening_ids = set(result.get("screening_candidate_ids", []))
            accepted_run_ids = {row["run_id"] for row in reusable if row["candidate_id"] in accepted_screening_ids}
            provenance["screening_run_ids"] = sorted(accepted_run_ids)
            provenance["screening_candidates"] = [
                {k: row[k] for k in ("candidate_id", "params", "run_id", "status")}
                for row in screened_rows if row.get("candidate_id") in accepted_screening_ids
                and row.get("status") == "COMPLETED" and row.get("run_id") in accepted_run_ids
            ]
        _atomic(archive, {
            "optimizer": optimizer,
            "evaluations": charged,
            "feasible": result.get("feasible"),
            "budget_exhausted": result.get("budget_exhausted"),
            "history": result.get("history", []),
            "actual_methods": methods,
            "reused_screening": reused,
            **provenance,
            "entries": manifest["runs"],
        })
        completed_identity = self._source_identity()
        artifact = {
            "campaign_dir": str(campaign_dir),
            "archive": str(archive),
            "manifest": str(campaign_dir / "optimization_manifest.json"),
            "gate": str(campaign_dir / "optimization_gate.json"),
            "front_size": len(front),
            "optimizer": optimizer,
            "actual_methods": methods,
            "reused_screening": reused,
            "evaluations": charged,
            "pending_approval": bool(manifest["pending_candidates"]),
            "source_identity": source_identity if source_identity == completed_identity else {},
            "source_changed_during_stage": source_identity != completed_identity,
            "recorded_at": _now(),
        }
        self.state.pop("in_flight", None)
        self.state["artifacts"]["search"] = artifact
        self.state["stage"] = "search"
        self.state["history"].append({"stage": "search", "optimizer": optimizer, "at": _now()})
        self._save()
        return artifact

    def _front(self, entries: Iterable[Any]) -> list[Any]:
        from .optimize import ParetoArchive

        archive = ParetoArchive(self.case.objectives)
        for entry in entries:
            archive.add(entry)
        return archive.feasible_front()

    def _replay(self, evidence):
        from .workflow_evidence import replay_selected
        if self.plan.strategy.get("optimizer") == "none":
            archive = self._require("screening")["manifest"]
        else:
            archive = self._require("search")["archive"]
        return replay_selected(self.case, self.plan.verification_profile, evidence["campaign_dir"],
                               evidence["run_id"], archive, self.native_checks)

    @_serialized
    def record_acceptance(self, report: Mapping[str, Any]) -> dict[str, Any]:
        self._require("screening" if self.plan.strategy.get("optimizer") == "none" else "search")
        if not isinstance(report, Mapping) or not report:
            raise WorkflowError("acceptance report is required")
        if "campaign_dir" in report and "run_id" in report:
            assessment = self._replay(report)
        elif report.get("passed") is True:
            raise WorkflowGateError("positive acceptance requires a declared full-model recipe and a guarded run")
        else:
            assessment = {"passed": False, "source": "diagnostic", "report": dict(report)}
        self.state["artifacts"].pop("delivery", None)
        self.state["artifacts"]["acceptance"] = assessment
        self.state["stage"] = "acceptance"
        self.state["history"].append({"stage": "acceptance", "at": _now()})
        self._save()
        return self.state["artifacts"]["acceptance"]

    @_serialized
    def record_delivery(self, report_path: str) -> dict[str, Any]:
        self._require("acceptance")
        if not Path(report_path).is_file():
            raise WorkflowError("delivery report does not exist: %s" % report_path)
        self.state["artifacts"]["delivery"] = {"report": str(report_path), "recorded_at": _now()}
        self.state["stage"] = "delivery"
        self.state["history"].append({"stage": "delivery", "report": str(report_path), "at": _now()})
        self._save()
        return self.state["artifacts"]["delivery"]

    def _has_artifact(self, stage, name, record):
        if name == "baseline_run_id" and stage == "baseline":
            return bool(record.get("run_id"))
        if name == "acceptance_report" and stage == "acceptance":
            return bool(record)
        value = record.get(name)
        if name in {"report", "manifest", "archive", "gate", "campaign_dir"}:
            if not isinstance(value, str) or not value:
                return False
            path = Path(value)
            return path.is_dir() if name == "campaign_dir" else path.is_file()
        return bool(value or record.get("artifacts", {}).get(name))

    def _process_gate(self, stage):
        record = self.state["artifacts"].get(stage) or {}
        try:
            gate = json.loads(Path(record["gate"]).read_text(encoding="utf-8"))
            manifest = json.loads(Path(record["manifest"]).read_text(encoding="utf-8"))
            measured = any(self._measured(row) for row in manifest["runs"])
            if stage == "search" and not measured and manifest.get("exhausted_from_screening"):
                screening = self.state["artifacts"].get("screening") or {}
                source = json.loads(Path(screening["manifest"]).read_text(encoding="utf-8"))["runs"]
                reusable = [row for row in source if self._measured(row)]
                measured = (bool(reusable) and self._can_reuse_screening(screening, source)
                            and self.search_space.exhausted(row["params"] for row in reusable))
            return (gate["passed"] is True and gate["campaign_id"] == manifest["campaign_id"] == self.config.campaign_id
                    and manifest["case_id"] == self.case.case_id and manifest["builder_id"] == self.config.builder_id
                    and not record.get("pending_approval") and not record.get("source_changed_during_stage")
                    and not manifest.get("pending_candidates") and measured)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def gate(self) -> dict[str, Any]:
        self.state = self._load_state()
        artifacts = self.state["artifacts"]
        checks = {"plan": self.state_path.is_file()}
        for stage in STAGES[1:]:
            if stage == "search" and self.plan.strategy.get("optimizer") == "none":
                continue
            record = artifacts.get(stage) or {}
            checks[stage] = bool(record) and all(self._has_artifact(stage, name, record)
                for name in self.plan.required_artifacts.get(stage, []))
        for stage in ("screening", "search"):
            if artifacts.get(stage):
                checks[stage + "_gate"] = self._process_gate(stage)
        process_complete = all(checks.values()) and not self.state.get("in_flight")
        baseline = artifacts.get("baseline") or {}
        base_dir = (baseline.get("artifacts") or {}).get("campaign_dir")
        from .design_history import load_study_history
        from .workflow_evidence import verified_baseline
        assessment = artifacts.get("acceptance") or {}
        checks["baseline_measured"] = False
        checks["design_accepted"] = False
        evidence_error = None
        try:
            if base_dir:
                checks["baseline_measured"] = verified_baseline(load_study_history(base_dir, self.case), baseline["run_id"])
            if assessment.get("source") == "full_model_replay" and assessment.get("passed") is True:
                current = self._replay(assessment)
                checks["design_accepted"] = json.dumps(current, sort_keys=True) == json.dumps(assessment, sort_keys=True)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, WorkflowGateError) as exc:
            evidence_error = str(exc)
        return {
            "passed": bool(process_complete and all(checks.values())),
            "workflow_complete": bool(process_complete),
            "evidence_error": evidence_error,
            "in_flight": self.state.get("in_flight"),
            "checks": checks,
            "stage": self.state["stage"],
            "state_path": str(self.state_path),
            "deviations": list(self.state.get("deviations") or []),
        }
