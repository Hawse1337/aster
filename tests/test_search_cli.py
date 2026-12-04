import json
from dataclasses import asdict
from pathlib import Path

import pytest

from aster.cli import main
from aster.parametric.registry import CaseRegistration
from test_opt_workflow import _FakeBridge, _case, _config


EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.mark.parametrize("name,count", [("search_lens2g4_10g.json", 10), ("search_lwa.json", 4)])
def test_preflight_examples_use_real_case_geometry_without_guard(name, count, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("aster.search_cli._guard_bridge", lambda: pytest.fail("offline preflight opened guard"))
    report = tmp_path / "report.json"
    assert main(["search", "preflight", "--plan", str(EXAMPLES/name), "--out", str(report)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == json.loads(report.read_bytes())
    assert out["kind"] == "candidate_proposal" and out["solver_calls"] == 0
    assert out["coverage"]["unique"] == count and len(out["coverage"]["strata"]) > 1
    assert out["coverage"]["missing_anchors"] == []


def test_search_init_and_real_stage_gates(tmp_path, monkeypatch, capsys):
    project = tmp_path / "base.aedt"
    project.write_bytes(b"fixture")
    config = tmp_path / "builder.json"
    config.write_text(json.dumps(asdict(_config(tmp_path, project))))
    plan = tmp_path / "project-plan.json"
    registration = CaseRegistration("workflow-test", lambda: _case(project))
    monkeypatch.setattr("aster.search_cli.get_case", lambda _: registration)

    class Bridge(_FakeBridge):
        def close(self):
            pass

    monkeypatch.setattr("aster.search_cli._guard_bridge", Bridge)
    assert main(["search", "init", "--case", "workflow-test", "--out", str(plan)]) == 0
    data = json.loads(plan.read_bytes())
    assert data["strategy"]["screening"] == "stratified_maximin" and data["strategy"]["optimizer"] == "auto"
    data["budget"].update(screening_candidates=3, optimizer_evaluations=2)
    plan.write_text(json.dumps(data))
    args = ["--plan", str(plan), "--config", str(config)]
    with pytest.raises(SystemExit) as gated:
        main(["search", "refine", *args])
    assert gated.value.code == 2
    assert main(["search", "baseline", *args, "--run-id", "fixture-baseline"]) == 0
    assert main(["search", "screen", *args, "--seed", "4"]) == 0
    capsys.readouterr()
    assert main(["search", "refine", *args, "--seed", "4"]) == 0
    stage = json.loads(capsys.readouterr().out)
    assert stage["kind"] == "guarded_stage" and stage["outcomes"] == {"COMPLETED": 2}
    assert stage["stage_gate_passed"] and Path(stage["archive"]).is_file()
