"""Search feasibility, evidence provenance, budget and mixed-space regression cases."""
from dataclasses import asdict, replace
import json
from unittest.mock import patch

import numpy as np
import pytest

from aster.core import ParamSpace, ParamSpec
from aster.optimizer.portfolio import run_portfolio, validate_portfolio
from aster.search_space import SearchSpace
from aster.surrogate.backends import BatchSelection
from aster.synthetic import SyntheticProblem, build_case, evaluate_candidate


class StubSolver:
    def __init__(self, case):
        self.case = case
        self.calls = []

    def evaluate(self, candidate):
        assert candidate.params not in self.calls
        self.calls.append(candidate.params)
        e = evaluate_candidate(self.case, candidate.params, SyntheticProblem())
        return replace(e, run_id=f"fixture-{len(self.calls)}")


def setup():
    case = build_case()
    space = SearchSpace(case.family.param_space, {"parameters": {"x2": {"high": "x1"}}})
    executor = StubSolver(case)
    designs = [{"x1": .2, "x2": .1}, {"x1": .8, "x2": .2}, {"x1": .6, "x2": .4}, {"x1": .9, "x2": .8}]
    prior = [executor.evaluate(case.make_candidate(p)) for p in designs]
    return case, space, executor, prior


def test_constrained_evolution_uses_screened_designs_and_honors_budget():
    case, space, executor, prior = setup()
    result = run_portfolio(case, executor, method="auto", budget=13, generations=4,
                           pop_size=4, initial_entries=[asdict(e) for e in prior], space=space,
                           initial_params=[e.params for e in prior], options={"evaluation_cost": "cheap"})
    assert result["reused_screening"] == 4
    assert result["evaluations"] == len(result["entries"]) == 13
    assert all(h["policy"] == "moead" for h in result["history"])
    assert any(h["method"] == "moead" and h["proposal_calls"] for h in result["history"])
    assert all(p["x2"] <= p["x1"] for p in executor.calls)
    assert all(e.run_id not in {s.run_id for s in prior} for e in result["entries"])
    json.dumps(result["history"], allow_nan=False)


def test_acquisition_train_decode_roundtrip_predictions_and_scoped_constraints():
    case, space, executor, prior = setup()
    # A per-band guard failure survives a favorable scalar.
    prior[0] = replace(prior[0], feasible=False, violations={"s11": 4.0})
    dry = asdict(prior[1])
    dry["origin"] = {"source": "PREDICTED"}
    incomplete = asdict(prior[2])
    incomplete["metrics"] = {}
    seen = {}
    def select(x,y,bounds,**kwargs):
        seen.update(x=x, y=y, **kwargs)
        return BatchSelection(np.array([[.7,.5]]), "qlognparego", diagnostics={"quality":float("nan")})
    with patch("aster.surrogate.backends.available_methods", return_value={"qlognehvi": True}), \
         patch("aster.surrogate.backends.select_batch", side_effect=select):
        result = run_portfolio(case, executor, method="qlognparego", budget=1,
                               initial_entries=[prior[0],dry,incomplete,prior[3]], space=space,
                               options={"weights":[.9,.1]})
    assert result["reused_screening"] == 2
    assert np.allclose(seen["x"][0],space.to_unit(prior[0].params))
    assert seen["constraint_obs"][0][0] == 4.0
    assert seen["y"][0][0] == -prior[0].metrics["peak_gain"]
    assert seen["weights"] == [.9,.1]
    assert executor.calls[-1] == space.sample([.7,.5])
    assert result["history"][0]["diagnostics"]["quality"] is None


def test_multiregion_uses_separate_domains_and_shrinks_on_unsuccessful_attempts():
    case, space, executor, prior = setup()
    original = executor.evaluate
    executor.evaluate = lambda c: replace(original(c), status="FAILED", feasible=False)
    def select(x,y,bounds,**kwargs):
        rng = np.random.default_rng(kwargs["seed"])
        return BatchSelection(rng.uniform(bounds[:,0], bounds[:,1], (1,2)), "qlognehvi")
    with patch("aster.surrogate.backends.available_methods",return_value={"qlognehvi":True}), \
         patch("aster.surrogate.backends.select_batch", side_effect=select):
        result = run_portfolio(case, executor, method="multi_trust_region", budget=6,
                               initial_entries=prior, space=space, options={"batch_size":1})
    assert {h["region"] for h in result["history"]} == {0,1}
    assert any(h["next_radius"] < h["radius"] for h in result["history"])
    assert result["feasible"] == 0 and result["evaluations"] > 2


def test_auto_handles_nominal_choices_without_numeric_gp_and_never_dispatches_predictions():
    case = build_case()
    case.family.param_space = ParamSpace([*case.family.param_space,
        ParamSpec("material","",0,1,"foam",kind="choice",choices=("foam","resin","ceramic"))])
    with pytest.raises(ValueError,match="nominal"):
        validate_portfolio(case,"qlognehvi")
    solver = StubSolver(case)
    original = solver.evaluate
    solver.evaluate = lambda c: replace(original(c),status="PREDICTED",feasible=True)
    result = run_portfolio(case,solver,method="auto",budget=4,pop_size=2)
    assert result["history"][0]["policy"] == "moead"
    assert result["feasible"] == 0
    assert all(e.status == "PREDICTED" and not e.feasible for e in result["entries"])


def test_auto_failed_holdout_logs_actual_fallback_and_counts_failures():
    case, space, solver, prior = setup()
    evaluate = solver.evaluate
    solver.evaluate = lambda c: replace(evaluate(c), feasible=False, status="FAILED")
    with patch("aster.surrogate.backends._quality", return_value=[{"usable":False}]):
        result = run_portfolio(case, solver, method="auto", budget=2, space=space,
                               initial_entries=prior, options={"batch_size":2})
    assert result["requested_method"] == "auto"
    assert result["evaluations"] == 2 and result["budget_exhausted"]
    assert result["feasible"] == 0
    assert result["history"][0]["method"] == "diverse_ei"
    assert result["history"][0]["diagnostics"]["quality_gate"] == "exploration_only"
    assert result["actual_methods"] == ["diverse_ei"]
    assert result["method_counts"] == {"diverse_ei":2}
    assert result["screening_run_ids"] == [p.run_id for p in prior]


def test_duplicate_proposals_and_failed_screening_are_never_charged_twice():
    case, space, solver, prior = setup()
    failed = replace(prior[0], status="FAILED", feasible=False)
    def select(x,y,bounds,**kwargs):
        # Force both a failed screening point and an eligible cached point.
        return BatchSelection([space.to_unit(failed.params), x[0]], "qlognehvi")
    with patch("aster.surrogate.backends.available_methods",return_value={"qlognehvi":True}), \
         patch("aster.surrogate.backends.select_batch",side_effect=select):
        result = run_portfolio(case,solver,method="qlognehvi",budget=2,space=space,
                               initial_entries=[failed,*prior[1:]])
    assert result["method_counts"] == {"recovery_sampling":2}
    assert result["reused_screening"] == 3 and result["evaluations"] == 2
    assert len(solver.calls) == 6
