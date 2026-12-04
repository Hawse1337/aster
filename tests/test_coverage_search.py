"""Cross-project screening, measured ancestry, and budgeted coverage promotion."""
from dataclasses import replace
import json

import pytest

from aster.core import ParamSpace, ParamSpec
from aster.coverage_search import plan_screen, promote, propose_next
from aster.search_space import SearchSpace
from aster.synthetic import build_case


def _row(case, point, run_id, *, gain=6., s11=-15., **overrides):
    return {"params": point, "status": "COMPLETED", "run_id": run_id, "feasible": gain >= 5 and s11 <= -10,
            "metrics": {"peak_gain": gain, "s11": s11},
            "family_id": case.family.family_id, **overrides}


def test_initial_anchors_and_rejected_pool_are_visible_and_reproducible():
    case = build_case()
    declaration = {"constraints": {"inside": "x1 + x2 <= 1", "wall": "x2 <= 0.8"},
                   "features": {"x1": {"range": [0, 1], "bins": [0.25, 0.75]}},
                   "anchors": [{"x1": 0., "x2": 0.2}, {"x1": 0.2, "x2": 0.2}]}
    space = SearchSpace(case.family.param_space, declaration)
    points, report = plan_screen(space, 7, 2, pool_size=110)
    assert points[:2] == space.anchors and len(points) == 7
    assert len({space.stratum(p) for p in points}) == 3
    assert report["rejected"] and report["rejection_reasons"]["constraint:inside"] > 0
    assert report["pool_unique"] + report["duplicates"] + report["rejected"] == report["attempted"] == 110
    assert plan_screen(space, 7, 2, pool_size=110) == (points, report)
    with pytest.raises(ValueError, match="anchors"):
        plan_screen(space, 1)


def test_mome_learns_only_from_eligible_elites_and_does_not_repeat_failed_points():
    case = build_case()
    space = SearchSpace(case.family.param_space, {"features": {"x1": {"range": [0,1], "bins": [.5]}}})
    rows = [_row(case, {"x1": .2, "x2": .3}, "north"),
            _row(case, {"x1": .3, "x2": .5}, "dominated", gain=5.5),
            _row(case, {"x1": .8, "x2": .1}, "south", gain=7),
            _row(case, {"x1": .9, "x2": .7}, "fake", status="FAILED"),
            _row(case, {"x1": .75, "x2": .8}, "incomplete", metrics={"peak_gain": 5}),
            _row(case, {"x1": .5, "x2": .5}, "predicted", status="PREDICTED"),
            _row(case, {"x1": .5, "x2": .4}, "unknown", is_prediction=True)]
    chosen, report = propose_next(case, space, rows, 5, 11)
    assert len(chosen) == 5 and all(p not in [r["params"] for r in rows[:5]] for p in chosen)
    assert {i for c in report["elite_archive"] for i in c["run_ids"]} == {"north", "south"}
    assert report["previous_unique_attempts"] == 5 and report["measured_parents"] == 3
    json.dumps(report, allow_nan=False)
    next_rows = rows + [_row(case, p, str(i)) for i, p in enumerate(chosen)]
    second, _ = propose_next(case, space, next_rows, 3, 12)
    assert all(p not in chosen for p in second)


def test_discrete_space_exhaustion_and_pending_run_are_accounted_for():
    case = build_case()
    space = SearchSpace(ParamSpace([ParamSpec("mode", "", 0, 1, "on", kind="choice", choices=("on", "off"))]))
    case = replace(case, family=replace(case.family, param_space=space.param_space))
    rows = [_row(case, {"mode": "on"}, "running", status="RUNNING"),
            _row(case, {"mode": "off"}, "failed", status="MODEL_FAILED")]
    points, report = propose_next(case, space, rows, 4)
    assert points == [] and report["duplicates"] == report["attempted"]
    assert report["measured_parents"] == 0


def test_promotion_retains_measured_quality_and_rare_geometry():
    case = build_case()
    space = SearchSpace(case.family.param_space, {"features": {"x1": {"range": [0,1], "bins": [.5]}}})
    rows = [_row(case, {"x1": n/10, "x2": .2}, f"dense-{n}", gain=8-n/10.) for n in range(4)]
    rare = _row(case, {"x1": .8, "x2": .35}, "rare", gain=4.9)
    chosen, report = promote(case, space, rows + [rare], 3)
    assert chosen == [rows[0]["params"], rows[1]["params"], rare["params"]]
    assert report["coverage_seats"] == ["rare"]
    assert promote(case, space, rows + [rare], 0)[0] == []


def test_model_assisted_search_uses_observations_and_reports_its_validation():
    case = build_case()
    space = SearchSpace(case.family.param_space)
    rows = [_row(case, {"x1": i/12, "x2": .5}, str(i), gain=6+i/12) for i in range(13)]
    points, report = propose_next(case, space, rows, 4, method="surrogate_qd")
    assert len(points) == 4 and report["surrogate"]["status"] == "used"
    assert report["surrogate"]["loo_mse"][0] < report["surrogate"]["mean_baseline_loo_mse"][0]
    assert not any("metrics" in p for p in points)
    assert propose_next(case, space, rows[:3], 2, method="surrogate_qd")[1]["surrogate"]["status"] == "insufficient_data"
