"""Exercise candidate planning, real workflow accounting and saved stage evidence together."""
import json
import hashlib
from pathlib import Path

import pytest

from aster.approved_builder import ApprovedBuilderExecutor
from aster.opt_workflow import OptimizationPlan, WorkflowRunner
from test_opt_workflow import _case, _config, _FakeBridge


class RecordingBridge(_FakeBridge):
    def __init__(self, script_sha256=None, project_sha256=None):
        self.values = []
        self.script_sha256 = script_sha256
        self.project_sha256 = project_sha256

    def run_approved_builder(self, **kwargs):
        self.values.append(kwargs["params"]["x"])
        return {**super().run_approved_builder(**kwargs), "run_id": f"fixture-{len(self.values)}",
                "script_sha256": self.script_sha256, "project_sha256": self.project_sha256}


@pytest.mark.parametrize("screener", ["mome", "surrogate_qd"])
def test_adaptive_workflow_preserves_anchors_protocol_and_new_call_budget(tmp_path, screener, monkeypatch):
    baseline = tmp_path / "fixture.aedt"
    baseline.write_text("offline fixture")
    case = _case(baseline)
    script = tmp_path / "builder.py"
    script.write_text("def run(): pass\n", encoding="utf-8")
    script_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    registry = tmp_path / "builders.json"
    registry.write_text(json.dumps({"builders":{"demo":{"script":str(script),"sha256":script_sha}}}),
                        encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(registry))
    bridge = RecordingBridge(script_sha, hashlib.sha256(baseline.read_bytes()).hexdigest())
    plan = OptimizationPlan(case_id=case.case_id,
        strategy={"screening": screener, "optimizer": "auto"},
        design_space={"features": {"x": {"range": [0, 10], "bins": [4, 7]}}, "anchors": [{"x": 0}, {"x": 10}]},
        budget={"screening_candidates": 8, "optimizer_evaluations": 4},
        screening_options={"batch_size": 3, "promotion_count": 3})
    cfg = _config(tmp_path, baseline)
    runner = WorkflowRunner(case, cfg, plan, bridge=bridge)
    assert runner.preview_screening(seed=12)["selected"][:2] == [{"x": 0}, {"x": 10}]
    assert not bridge.values
    runner.record_baseline("baseline")
    screen = runner.run_screening(seed=12)
    assert screen["evaluations"] == 8 and len(screen["selection_rounds"]) == 3
    assert len(screen["search_seeds"]) == 3 and Path(screen["preflight"]).is_file()
    reopened = WorkflowRunner(case, cfg, plan, bridge=bridge)
    search = reopened.run_search(seed=8)
    assert search["reused_screening"] == 8 and search["evaluations"] == 4
    assert len(set(bridge.values)) == len(bridge.values) == 12
    archive = json.loads(Path(search["archive"]).read_text())
    assert len(archive["entries"]) == 4 and len(archive["screening_run_ids"]) == 8
    assert {row["run_id"] for row in archive["screening_candidates"]} == set(archive["screening_run_ids"])
    assert "moead" in archive["actual_methods"]


@pytest.mark.parametrize("protocols", [{}, {"screening": "coarse", "search": "full"}])
def test_custom_or_different_solver_protocol_does_not_warm_train(tmp_path, protocols):
    baseline = tmp_path / "fixture.aedt"
    baseline.write_text("offline fixture")
    case = _case(baseline)
    plan = OptimizationPlan(case_id=case.case_id, strategy={"screening":"stratified_maximin","optimizer":"moead"},
        evaluation_protocols=protocols, budget={"screening_candidates":4, "optimizer_evaluations":3})
    bridge = RecordingBridge()
    runner = WorkflowRunner(case, _config(tmp_path, baseline), plan,
        executor_factory=lambda bound, cfg: ApprovedBuilderExecutor(bound, cfg, bridge))
    runner.record_baseline("baseline")
    runner.run_screening(seed=0)
    search = runner.run_search(seed=2)
    archive = json.loads(Path(search["archive"]).read_text())
    assert archive["same_evaluation_protocol"] is False and archive["reused_screening"] == 0
    assert search["evaluations"] == 3
