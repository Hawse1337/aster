from dataclasses import replace
import json
import pytest

from aster.cli import main
from aster.strategy_comparison import Attempt, _demo, run_paired_comparison, summarize
from aster.optimizer.portfolio import validate_portfolio
from aster.synthetic import SyntheticProblem, build_case, evaluate_candidate


def test_moead_cli_uses_common_evidence_and_verification(tmp_path):
    target = tmp_path / "pair.json"
    assert main(["compare-strategies", "--demo", "--challenger", "moead", "--seconds","10",
                 "--reserve-seconds","2","--output",str(target)]) == 0
    ledger = json.loads(target.read_text(encoding="utf-8"))
    assert set(ledger["arms"]) == {"moead","nsga2"}
    assert ledger["contract"]["challenger"] == "moead"
    assert ledger["comparison"]["time_axis"] == "modelled_seconds"
    screens = lambda arm: [r for r in ledger["arms"][arm] if r["stage"] == "screening"]
    assert screens("nsga2") == screens("moead")
    costs = lambda arm: [r["seconds"] for r in ledger["arms"][arm]]
    assert sum(costs("moead")) == sum(costs("nsga2")) == 10
    assert any(r["method"] == "moead" for r in ledger["arms"]["moead"])
    assert all(r["source"] == "ANALYTIC" for rows in ledger["arms"].values() for r in rows)
    assert all(r["method"] == "full_verification" for rows in ledger["arms"].values()
               for r in rows if r["stage"] == "verification")
    output = tmp_path / "report.json"
    assert main(["compare-strategies","--report",str(target),"--output",str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == ledger["comparison"]
    ledger["arms"]["moead"][-1]["origin"] = {"source": "MEASURED"}
    with pytest.raises(ValueError, match="provenance"):
        summarize(ledger)


def test_legacy_paired_ledger_and_offline_validation(monkeypatch):
    ledger = _demo(6,2,1)
    ledger["contract"].pop("challenger")
    assert set(summarize(ledger)["arms"]) == {"nsga2","bayesian"}
    from aster.surrogate import backends
    monkeypatch.setattr(backends,"available_methods",lambda: pytest.fail("offline plan loaded Torch"))
    validate_portfolio(build_case(),"qlognehvi",check_backend=False)


def test_paired_real_contract_keeps_dependent_bounds_in_both_arms():
    case = build_case()
    declaration = {"parameters":{"x2":{"high":"x1"}}}
    submitted = []
    def fixture(arm,stage,candidate,remaining):
        assert candidate.params["x2"] <= candidate.params["x1"]
        submitted.append((arm,stage,candidate.candidate_id))
        e = evaluate_candidate(case,candidate.params,SyntheticProblem())
        return Attempt(replace(e,run_id=f"fixture-{len(submitted)}"),1,"MEASURED",stage=="verification" and e.feasible)
    result=run_paired_comparison(case,fixture,source="MEASURED",contract_id="fixture-contract",
                                 seconds=9,reserve_seconds=2,screening=4,challenger="moead",design_space=declaration)
    assert result["contract"]["design_space"]==declaration
    assert result["comparison"]["time_axis"]=="serial_solver_seconds"
    assert len([s for s in submitted if s[1]=="screening"])==4
    for name, rows in result["arms"].items():
        ids=[r["candidate_id"] for r in rows if r["stage"]!="verification"]
        assert len(ids)==len(set(ids))
        assert any(r["stage"]=="search" for r in rows)
        assert all(r["method"]=="stratified_maximin" for r in rows if r["stage"]=="screening")
