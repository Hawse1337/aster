import unittest

from aster.core import Constraint, ParamSpace, ParamSpec
from aster.feasibility_search import feasibility_candidates, feasibility_progress
from test_design_study import row, setup_study


class FeasibilitySearchTests(unittest.TestCase):
    def test_measured_shortfalls_mixed_units_and_missing_guard_evidence(self):
        constraints = [Constraint("g", "peak_gain", ">=", 7., "dBi", violation_scale=2.),
                       Constraint("r", "ripple", "<=", 2., "dB", violation_scale=.5),
                       Constraint("t", "beam_theta", "==", 90., "deg", violation_scale=10.)]
        metrics = {"peak_gain": 6., "ripple": 3., "beam_theta": 85.}
        reports = [{"run_id": rid, "complete": complete, "sampled_pass": False, "base_pass": False,
                    "metrics": metrics} for rid, complete in
                   (("measured", True), ("partial", False), ("guard", True))]
        raw = [{"run_id": r["run_id"], "status": "COMPLETED"} for r in reports]
        raw[-1]["metrics"] = {"g": {"value": 20., "passed": False}}
        raw.append({"run_id": "crashed", "status": "FAILED", "error_code": "LICENSE"})
        result = feasibility_progress(reports, constraints, raw)
        self.assertEqual(result["repair_run_ids"], ["measured"])
        measured = result["rows"]["measured"]
        self.assertAlmostEqual(measured["total_violation"], 3.)
        self.assertEqual([d["shortfall"] for d in measured["constraints"]], [1., 1., 5.])
        self.assertEqual([d["unit"] for d in measured["constraints"]], ["dBi", "dB", "deg"])
        self.assertIsNone(result["rows"]["partial"]["total_violation"])
        self.assertEqual(result["rows"]["guard"]["constraints"][0]["state"], "unquantified_failure")
        self.assertNotIn("crashed", result["rows"])
        self.assertEqual(result["failed_attempts"][0]["failure_kind"], "environment")

    def test_local_direction_and_distant_exploration_without_reserved_points(self):
        space = ParamSpace([ParamSpec("x", "mm", 0., 10., 5.), ParamSpec("shape", "", 0., 1., "A",
                          kind="choice", choices=("A", "B"))])
        reports = [{"run_id": rid, "params": {"x": x, "shape": "A"}}
                   for rid, x in (("close", 5.), ("far", 7.))]
        progress = {"repair_run_ids": ["close", "far"],
                    "rows": {"close": {"total_violation": 1.}, "far": {"total_violation": 8.}}}
        def legal(params):
            return params["x"] != 8.
        args = dict(count=2, seed=9, validator=legal)
        a, b = feasibility_candidates(space, reports, progress, **args)
        self.assertEqual((a["role"], b["role"]), ("repair", "explore"))
        self.assertEqual((a["anchor_run_id"], a["params"]["x"]), ("close", 4.))
        self.assertEqual(b["params"]["shape"], "B")
        self.assertEqual([a, b], feasibility_candidates(space, reports, progress, **args))
        self.assertTrue(all(legal(i["params"]) for i in (a, b)))
        self.assertEqual([], feasibility_candidates(space, reports, progress, count=2, seed=9,
                                                   validator=lambda _: False))

    def test_design_study_uses_closest_anchor_and_explores_in_an_affordable_batch(self):
        study = setup_study(cost_seconds={"geometry": 10., "frequency": 1000., "coverage": 1000.})
        base = study.space.default()
        near = row(study, "closest", horizon=3.5)
        far = row(study, "furthest", horizon=.5, params={**base, "ring_outer": 3.5})
        missing = row(study, "missing", horizon=5.)
        missing["coverage_snapshots"] = []
        infrastructure = {**row(study, "license"), "status": "FAILED", "error_code": "LICENSE"}
        result = study.plan([near, far, missing, infrastructure], count=2, budget_seconds=20, seed=2)
        progress = result["feasibility_progress"]
        self.assertEqual(progress["repair_run_ids"], ["closest", "furthest"])
        self.assertEqual(progress["rows"]["missing"]["state"], "unknown")
        self.assertNotIn("license", progress["rows"])
        self.assertEqual(progress["failed_attempts"][0]["failure_kind"], "environment")
        self.assertEqual(len(result["actions"]), 2)
        self.assertEqual({a["kind"] for a in result["actions"]}, {"geometry"})
        details = {a["detail"]["search_role"]: a["detail"] for a in result["actions"]}
        self.assertEqual(set(details), {"repair", "explore"})
        self.assertEqual(details["repair"]["anchor_run_id"], "closest")
        self.assertLessEqual(result["estimated_seconds"], 20.)

    def test_serial_exploration_cycle_uses_distinct_measured_geometries(self):
        space = ParamSpace([ParamSpec("x", "mm", 0, 10, 5, kind="int")])
        reports = [{"run_id": str(i), "params": {"x": i}} for i in range(4)]
        progress = {"repair_run_ids": ["3"],
                    "rows": {"3": {"total_violation": 1.}}}
        args = dict(count=1, seed=1, validator=lambda p: p["x"] <= 9)
        result = feasibility_candidates(space, reports, progress, **args)
        self.assertEqual(result[0]["role"], "explore")
        self.assertEqual(result[0]["params"], {"x": 9})
        repeats = [*reports, {"run_id": "repeat", "params": {"x": 3}}]
        self.assertEqual(result, feasibility_candidates(space, repeats, progress, **args))

    def test_guard_failure_without_quantified_gap_is_kept_when_another_limit_fails(self):
        study = setup_study()
        measured = row(study, "contradictory", horizon=2.)
        measured["metrics"]["ripple"] = {"value": 6., "passed": False}
        measured["metrics"]["bandwidth"] = {"value": 3.5, "passed": False}
        plan = study.plan([measured], budget_seconds=100., count=1)
        evidence = plan["feasibility_progress"]["rows"]["contradictory"]
        checks = {c["id"]: c for c in evidence["constraints"]}
        self.assertEqual(checks["bandwidth"]["state"], "unquantified_failure")
        self.assertEqual(checks["ripple"]["shortfall"], 3.)
        self.assertIsNone(evidence["total_violation"])


if __name__ == "__main__":
    unittest.main()
