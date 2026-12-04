import json
from dataclasses import replace

import pytest

from aster.cases import lwa
from aster.core import ParamSpace, ParamSpec
from aster.search_space import CandidateRejected, SearchSpace
from aster.workflow_space import _parameter
from aster.workflow_screening import preview_screening
from aster.opt_workflow import OptimizationPlan


def foil_space():
    # The dependent variable deliberately precedes both its parents.
    params = ParamSpace([
        ParamSpec("length", "mm", 0, 6, 0),
        ParamSpec("mode", "", 0, 1, "flat", kind="choice", choices=("flat", "extended", "tapered")),
        ParamSpec("radius", "mm", 1, 6, 2),
    ])
    rules = {
        "parameters": {"length": {"active_if": "mode != 'flat'", "high": "room"}},
        "derived": {"end_radius": "length + radius", "room": "6 - radius"},
        "features": {
            "length": {"range": [0, 5], "bins": [0, 2]},
            "mode": {"choices": ["flat", "extended", "tapered"]},
        },
        "constraints": {"supported": "end_radius <= 6"},
        "anchors": [{"mode": "flat"}, {"mode": "extended", "radius": 1, "length": 5}],
    }
    return SearchSpace(params, rules)


def test_feasible_decode_conditional_fields_and_inverse():
    space = foil_space()
    assert space.canonical({"mode": "flat", "radius": 4}) == {"mode": "flat", "length": 0., "radius": 4.}
    assert space.sample([1., .5, .4]) == {"mode": "extended", "length": 3., "radius": 3.}
    for u in ([0, 0, 0], [1, 1, 1], [.43, .7, .23], [.88, .45, .12]):
        design = space.sample(u)
        copy = space.sample(space.to_unit(design))
        assert copy["mode"] == design["mode"]
        for key in ("radius", "length"):
            assert copy[key] == pytest.approx(design[key])
        assert space.derived(design)["end_radius"] <= 6
    with pytest.raises(CandidateRejected, match="bounds:length"):
        space.canonical({"mode": "extended", "radius": 4., "length": 4.})
    with pytest.raises(CandidateRejected, match="missing:length"):
        space.canonical({"mode": "extended", "radius": 4.})


def test_audit_preserves_distinct_designs_and_unordered_categories():
    space = foil_space()
    flat = {"mode": "flat", "radius": 2., "length": 0.}
    points = [flat, {**flat, "length": 1}, {**flat, "radius": 3},
              {**flat, "mode": "extended"}, {**flat, "mode": "tapered"},
              {**flat, "mode": "extended", "length": 6.}]
    clean, report = space.audit(points)
    assert len(clean) == report["unique"] == 4
    assert report["total"] == 6 and report["rejected"] == report["duplicates"] == 1
    assert report["rejection_reasons"] == {"bounds:length": 1}
    assert len(report["missing_anchors"]) == 1
    assert report["features"]["length"]["missing_boundaries"] == ["high"]
    assert report["features"]["length"]["constant"]
    assert report["features"]["mode"]["observed"] == ["flat", "extended", "tapered"]
    assert space.distance(flat, points[2]) == 0  # Equal descriptors, physically different radii.
    assert space.distance(flat, points[3]) == space.distance(flat, points[4])
    assert json.loads(json.dumps(report)) == report
    _, complete = space.audit(space.anchors)
    assert complete["features"]["length"]["missing_boundaries"] == []
    assert not complete["missing_anchors"]
    assert space.stratum(space.anchors[0]) != space.stratum(space.anchors[1])


def test_named_violations_and_registered_model_causes_are_counted():
    base = foil_space().param_space
    def registered(p):
        if p["radius"] > 5:
            raise ValueError("minimum_edge_clearance")
    space = SearchSpace(base, {
        "constraints": {"overlap": "length <= radius", "margin": "radius + length <= 4 or length == 0"},
    }, validator=registered)
    _, report = space.audit([
        {**base.default(), "length": 5}, {**base.default(), "radius": 6}])
    assert report["rejection_reasons"] == {
        "constraint:overlap": 1, "constraint:margin": 1, "model:minimum_edge_clearance": 1}
    assert report["valid"] == report["unique"] == 0
    with pytest.raises(CandidateRejected, match="minimum_edge_clearance"):
        space.sample([0., .5, 1.])


def test_integer_and_plan_grid_intersect_dynamic_bounds():
    raw = ParamSpec("x", "mm", 1, 6, 1)
    grid = _parameter(raw, {"low": 1., "high": 6., "step": 0.5})
    space = SearchSpace(ParamSpace([grid, ParamSpec("k", "", 0, 3, 2, kind="int")]), {
        "parameters": {"x": {"low": "1.3", "high": "k+0.1"}},
    })
    assert space.sample([0, .8])["x"] == 1.5
    assert space.sample([1, .8]) == {"x": 3, "k": 3}
    for x in [1.5, 2., 2.5, 3.]:
        assert space.sample(space.to_unit({"x": x, "k": 3})) == {"x": x, "k": 3}
    with pytest.raises(CandidateRejected, match="grid:x"):
        space.canonical({"x": 2.1, "k": 3})
    with pytest.raises(CandidateRejected, match="empty_bounds:x"):
        space.sample([.3, 0])
    with pytest.raises(CandidateRejected):
        space.canonical({"x": 2., "k": 2.5})


def test_registered_float_step_is_zero_based_and_leaves_off_grid_anchor_intact():
    base = ParamSpace([ParamSpec("x", "mm", .15, .96, .16, integer_step=.2)])
    space = SearchSpace(base, {"parameters": {"x": {"low": .31, "high": .91}},
                               "anchors": [{"x": .34}]})
    generated = {space.sample([u/100])["x"] for u in range(101)}
    assert generated == {.4, .6, .8}
    for val in generated:
        assert space.sample(space.to_unit({"x": val})) == {"x": val}
    assert space.audit([{"x": .34}, {"x": .4}])[0] == [{"x": .34}, {"x": .4}]
    assert space.anchors == [{"x": .34}]
    assert space.sample(space.to_unit(space.anchors[0])) == {"x": .4}

    narrow = SearchSpace(base, {"parameters": {"x": {"low": .31, "high": .38}},
                                "anchors": [{"x": .34}]})
    assert narrow.canonical(narrow.anchors[0]) == {"x": .34}
    with pytest.raises(CandidateRejected, match="empty_grid:x"):
        narrow.sample([.5])
    plan_grid = _parameter(base["x"], {"low": .15, "high": .95, "step": .2})
    explicit = SearchSpace(ParamSpace([plan_grid]))
    assert {explicit.sample([u/20])["x"] for u in range(21)} == {.15, .35, .55, .75, .95}


def test_dynamic_float_grid_accepts_a_boundary_equal_within_rounding_error():
    base = ParamSpace([
        ParamSpec("offset", "mm", 0, 1, .1, integer_step=.1),
        ParamSpec("x", "mm", 0, 1, .3, integer_step=.1),
    ])
    space = SearchSpace(base, {
        "parameters": {"x": {"low": "offset + 0.2", "high": "offset + 0.2"}},
        "constraints": {"on_bound": "x == offset + 0.2"},
    })
    assert space.sample([.1, .5]) == {"offset": .1, "x": .1 + .2}
    assert space.canonical({"offset": .1, "x": .3}) == {"offset": .1, "x": .1 + .2}


def test_nsga_start_skips_a_valid_historical_anchor_without_a_sampling_grid_point():
    from aster.optimizer.nsga2 import _seeded_sampling
    from aster.optimizer.nsga2 import run_nsga2
    from aster.optimizer.nsga3 import run_nsga3
    from aster.synthetic import SyntheticProblem, build_case, evaluate_candidate

    case = build_case()
    space = SearchSpace(case.family.param_space, {
        "constraints": {"cap": "x1 <= .27"},
        "anchors": [{"x1": .26}],
    })
    assert space.anchors == [{"x1": .26, "x2": .5}]
    # The registered 0.1 proposal step would change this measured design to 0.3.
    with pytest.raises(CandidateRejected, match="constraint:cap"):
        space.sample(space.to_unit(space.anchors[0]))
    assert _seeded_sampling(case, space.anchors, 4, 0, space) == {}

    class Executor:
        def evaluate(self, candidate):
            return evaluate_candidate(case, candidate.params, SyntheticProblem())

    for search in (run_nsga2, run_nsga3):
        result = search(case, Executor(), space=space, initial_params=space.anchors,
                        pop_size=4, generations=2, budget=4, seed=3)
        assert result["evaluations"] > 0


def test_exhaustion_requires_every_feasible_design_in_a_small_finite_space():
    discrete = SearchSpace(ParamSpace([
        ParamSpec("x", "", 0, 2, 0, kind="int"),
        ParamSpec("y", "", 0, 1, 0, kind="int"),
    ]), {"parameters": {"y": {"high": "min(1, x)"}}})
    points = [discrete.canonical({"x": x, "y": y})
              for x, y in ((0, 0), (1, 0), (1, 1), (2, 0), (2, 1))]
    assert discrete.exhausted(points)
    assert not discrete.exhausted(points[:-1])
    assert not discrete.exhausted(points, max_combinations=5)

    continuous = SearchSpace(ParamSpace([ParamSpec("x", "", 0, 1, .5)]))
    assert not continuous.exhausted([{"x": .5}])


@pytest.mark.parametrize("declaration", [
    {"parameters": {"radius": {"high": "end"}}, "derived": {"end": "radius"}},
    {"derived": {"bad": "radius.other"}},
    {"derived": {"bad": "__import__('os')"}},
    {"derived": {"bad": "[x for x in (1,2)]"}},
    {"derived": {"bad": "radius ** 1000000"}},
    {"constraints": {"typo": "rad < 4"}},
    {"features": {"r": {"expr": "radius", "range": [0, 2], "bins": [1, 1]}}},
    {"anchors": [{"length": -2}]},
])
def test_invalid_declarations_are_rejected_before_sampling(declaration):
    with pytest.raises(ValueError):
        SearchSpace(foil_space().param_space, declaration)


def test_cross_case_lwa_derivation_and_unusual_existing_parameter_name():
    nominal = lwa.space().default()
    space = SearchSpace(lwa.space(), {
        "derived": {"aperture": "p_mm*n_units", "taper": "max(abs(a1), abs(a2))"},
        "features": {"length_mm": {"expr": "aperture", "range": [48, 640]},
                     "taper_mm": {"expr": "taper", "range": [0, 1.5], "bins": [0]}},
        "anchors": [{}],
    })
    assert space.features(nominal) == {"length_mm": 200., "taper_mm": 0.}
    assert space.canonical(nominal) == nominal
    assert space.stratum(nominal) != space.stratum({**nominal, "a1": .5})
    strange = SearchSpace(ParamSpace([ParamSpec("width-mm", "mm", 0, 5, 2)]))
    assert strange.features({"width-mm": 2}) == {"width-mm": 2.}


def _preview(space, declaration, method, count, seed=42):
    template = lwa.build_case()
    case = replace(template, family=replace(template.family, param_space=space))
    plan = OptimizationPlan(case.case_id, strategy={"screening": method, "optimizer": "none"},
                            budget={"screening_candidates": count}, design_space=declaration)
    engine = SearchSpace(space, declaration)
    return preview_screening(case, plan, engine, seed=seed)


def test_workflow_lhs_samples_the_conditional_domain_and_reserves_anchors():
    # The feasible width is so thin that rejection sampling a full box would
    # be implausible; these points must originate inside the dependent domain.
    space = ParamSpace([ParamSpec("base", "mm", 0, 1, .5, integer_step=0),
                        ParamSpec("pos", "mm", 0, 2, .5, integer_step=0)])
    declaration = {"parameters": {"pos": {"low": "base", "high": "base+0.00001"}},
                   "anchors": [{}]}
    result = _preview(space, declaration, "lhs", 9)
    assert result == _preview(space, declaration, "lhs", 9)
    assert result["selected"][0] == space.default()
    assert len(result["selected"]) == 9
    assert not result["coverage"]["missing_anchors"]
    assert result["selection"]["attempted"] == 8
    for p in result["selected"]:
        assert p["base"] <= p["pos"] <= p["base"] + 1e-5
    assert len({int(p["base"]*8) for p in result["selected"][1:]}) == 8


def test_grid_reports_infeasible_points_and_underfill_after_full_lattice():
    space = ParamSpace([ParamSpec("a", "", 0, 1, 0, kind="int"), ParamSpec("b", "", 0, 1, 0, kind="int")])
    declaration = {"constraints": {"diagonal": "a == b"}, "anchors": [{}]}
    result = _preview(space, declaration, "grid", 4)
    assert result["selected"] == [{"a": 0, "b": 0}, {"a": 1, "b": 1}]
    diagnostics = result["selection"]
    assert diagnostics["unfilled_budget"] == 2 and diagnostics["stop_reason"] == "grid_exhausted"
    assert diagnostics["attempted"] == 4 and diagnostics["duplicates"] == 1
    assert diagnostics["rejection_reasons"] == {"constraint:diagonal": 2}
    assert result["solver_calls"] == 0


@pytest.mark.parametrize("method", ["grid", "lhs"])
def test_space_filling_reports_insufficient_budget_for_anchors(method):
    space = ParamSpace([ParamSpec("n", "", 1, 4, 2, kind="int")])
    with pytest.raises(ValueError, match="cannot accommodate 2 unique design anchors"):
        _preview(space, {"anchors": [{"n": 1}, {"n": 4}]}, method, 1)


def test_unconfigured_lhs_preserves_the_existing_doe_sequence():
    from aster.doe import plan_doe
    space = lwa.space()
    expected = plan_doe(space, lwa.build_case().case_id, count=7, seed=42).points
    assert _preview(space, {}, "lhs", 7)["selected"] == expected
