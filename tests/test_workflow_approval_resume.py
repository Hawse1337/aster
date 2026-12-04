"""Approval pauses and measured-search reuse at workflow entry points."""
import hashlib
import json
from pathlib import Path

import pytest

from aster.opt_workflow import OptimizationPlan, WorkflowGateError, WorkflowRunner
from test_opt_workflow import _FakeBridge, _case, _config


class ApprovalBridge(_FakeBridge):
    def __init__(self, script_sha256, project_sha256):
        self.approved = False
        self.calls = []
        self.script_sha256 = script_sha256
        self.project_sha256 = project_sha256

    def run_approved_builder(self, **kwargs):
        self.calls.append(kwargs["params"]["x"])
        if not self.approved:
            return {"approval_required": True, "status": "APPROVAL_REQUIRED"}
        result = super().run_approved_builder(**kwargs)
        return {**result, "run_id": f"fixture-{len(self.calls)}",
                "script_sha256": self.script_sha256, "project_sha256": self.project_sha256}


def _approved_fixture(tmp_path, monkeypatch):
    project = tmp_path / "base.aedt"
    project.write_text("approved project", encoding="utf-8")
    script = tmp_path / "builder.py"
    script.write_text("def run(): pass\n", encoding="utf-8")
    script_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    registry = tmp_path / "builders.json"
    registry.write_text(json.dumps({"builders": {"demo": {"script": str(script),
                                                         "sha256": script_sha}}}), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(registry))
    bridge = ApprovalBridge(script_sha, hashlib.sha256(project.read_bytes()).hexdigest())
    return project, bridge


def test_screening_resumes_saved_pending_queue_after_approval(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id,
                            budget={"screening_candidates": 2, "optimizer_evaluations": 2})
    config = _config(tmp_path, project)
    runner = WorkflowRunner(case, config, plan, bridge=bridge)
    runner.record_baseline("baseline")
    paused = runner.run_screening(candidates=[{"x": 0}, {"x": 10}])
    assert paused["pending_approval"] and paused["evaluations"] == 1
    assert not runner.gate()["checks"]["screening_gate"]
    assert bridge.calls == [0]

    bridge.approved = True
    resumed = WorkflowRunner(case, config, plan, bridge=bridge).run_screening()
    assert not resumed["pending_approval"]
    assert bridge.calls == [0, 0, 10]
    manifest = json.loads(Path(resumed["manifest"]).read_text(encoding="utf-8"))
    assert [row["status"] for row in manifest["runs"]] == [
        "APPROVAL_REQUIRED", "COMPLETED", "COMPLETED"]
    assert not manifest["remaining_candidates"]
    assert WorkflowRunner(case, config, plan, bridge=bridge).gate()["checks"]["screening_gate"]


def test_search_resumes_approved_candidates_without_duplicate_screening_calls(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    bridge.approved = True
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id,
                            strategy={"screening": "lhs", "optimizer": "moead"},
                            budget={"screening_candidates": 2, "optimizer_evaluations": 2})
    config = _config(tmp_path, project)
    runner = WorkflowRunner(case, config, plan, bridge=bridge)
    runner.record_baseline("baseline")
    runner.run_screening(candidates=[{"x": 0}, {"x": 10}])
    bridge.approved = False
    paused = runner.run_search(pop_size=4, generations=2, seed=7)
    assert paused["pending_approval"]
    before_retry = len(bridge.calls)
    assert not runner.gate()["checks"]["search_gate"]

    bridge.approved = True
    resumed = WorkflowRunner(case, config, plan, bridge=bridge).run_search(pop_size=4, generations=2, seed=7)
    assert not resumed["pending_approval"]
    assert len(bridge.calls) <= before_retry + 2
    assert WorkflowRunner(case, config, plan, bridge=bridge).gate()["checks"]["search_gate"]


def test_project_change_disables_screening_observation_reuse(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    bridge.approved = True
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id,
                            strategy={"screening": "lhs", "optimizer": "moead"},
                            budget={"screening_candidates": 2, "optimizer_evaluations": 2})
    config = _config(tmp_path, project)
    runner = WorkflowRunner(case, config, plan, bridge=bridge)
    runner.record_baseline("baseline")
    runner.run_screening(candidates=[{"x": 0}, {"x": 10}])
    project.write_text("revised project", encoding="utf-8")
    bridge.project_sha256 = hashlib.sha256(project.read_bytes()).hexdigest()
    search = WorkflowRunner(case, config, plan, bridge=bridge).run_search(pop_size=4, seed=8)
    assert search["reused_screening"] == 0
    archive = json.loads(Path(search["archive"]).read_text(encoding="utf-8"))
    assert archive["same_evaluation_protocol"] is False


def test_approval_change_during_search_preparation_blocks_training(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    bridge.approved = True
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id,
                            strategy={"screening": "lhs", "optimizer": "moead"},
                            budget={"screening_candidates": 2, "optimizer_evaluations": 2})
    runner = WorkflowRunner(case, _config(tmp_path, project), plan, bridge=bridge)
    runner.record_baseline("baseline")
    runner.run_screening(candidates=[{"x": 0}, {"x": 10}])
    previous_calls = len(bridge.calls)

    from aster.optimizer import portfolio
    validate = portfolio.validate_portfolio

    def approve_new_script(*args, **kwargs):
        script = tmp_path / "builder.py"
        script.write_text("def run(): return 1\n", encoding="utf-8")
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        registry = tmp_path / "builders.json"
        registry.write_text(json.dumps({"builders": {"demo": {"script": str(script),
                                                             "sha256": digest}}}), encoding="utf-8")
        return validate(*args, **kwargs)

    monkeypatch.setattr(portfolio, "validate_portfolio", approve_new_script)
    with pytest.raises(WorkflowGateError, match="preparing search"):
        runner.run_search(seed=8)
    assert len(bridge.calls) == previous_calls
    assert not runner.state.get("in_flight")


def test_stage_gate_rejects_missing_run_identity(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    bridge.approved = True
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id)
    runner = WorkflowRunner(case, _config(tmp_path, project), plan, bridge=bridge)
    runner.record_baseline("baseline")
    screen = runner.run_screening(candidates=[{"x": 5}])
    manifest_path = Path(screen["manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runs"][0]["run_id"] = None
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert not runner.gate()["checks"]["screening_gate"]


def test_search_gate_accepts_exhausted_finite_space_with_verified_reuse(tmp_path, monkeypatch):
    project, bridge = _approved_fixture(tmp_path, monkeypatch)
    bridge.approved = True
    case = _case(project)
    plan = OptimizationPlan(case_id=case.case_id,
                            strategy={"screening": "grid", "optimizer": "moead"},
                            parameter_space={"x": {"low": 0, "high": 10, "step": 5}},
                            budget={"screening_candidates": 3, "optimizer_evaluations": 2})
    config = _config(tmp_path, project)
    runner = WorkflowRunner(case, config, plan, bridge=bridge)
    runner.record_baseline("baseline")
    runner.run_screening(candidates=[{"x": 0}, {"x": 5}, {"x": 10}])
    search = runner.run_search(pop_size=4, seed=7)
    assert search["evaluations"] == 0
    assert search["reused_screening"] == 3
    assert len(bridge.calls) == 3
    assert runner.gate()["checks"]["search_gate"]
