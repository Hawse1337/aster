"""Progress follows returning measurements and retains attempts that spent budget."""
from dataclasses import replace
import unittest

from aster.cases.lens28_var import build_case
from aster.metrics import hypervolume_progress


class AttemptTimelineTests(unittest.TestCase):
    def test_feasible_delta_at_completion_and_flat_failed_infeasible_attempts(self):
        case = build_case()
        case = replace(case, objectives=case.objectives[:2])
        metrics = {"s11_bandwidth": 8, "peak_gain": 7, "directivity_horiz_db": 8,
                   "beam_theta": 90, "ripple": 1, "sll": -10}
        def run(rid, terminal, status, **extra):
            return dict(case=case.case_id, run_id=rid, status=status, metrics=metrics,
                        started_utc="2026-11-10T03:00:00Z", updated_utc=terminal, **extra)
        rows = [run("ok", "2026-11-10T04:00:00Z", "COMPLETED"),
                run("error", "2026-11-10T11:10:00+08:00", "FAILED"),
                {**run("bad", "2026-11-10T04:30:00Z", "COMPLETED"),
                 "metrics": {**metrics, "directivity_horiz_db": 1}},
                run("dry", "2026-11-10T05:30:00Z", "COMPLETED", dry_run=True)]
        report = hypervolume_progress(rows, case=case)
        events = report["attempts"]
        self.assertEqual([r["outcome"] for r in events], ["failed", "eligible", "infeasible"])
        self.assertEqual([r["cumulative_hv"] for r in events], [0., report["best"], report["best"]])
        self.assertEqual([r["marginal_hv"] for r in events], [0., report["best"], 0.])
        self.assertGreater(events[-1]["constraint_violation"], 0)
        guard = {**rows[0], "run_id": "guard", "metric_checks": {"ripple": False}}
        archived = hypervolume_progress([guard], case=case)
        self.assertEqual(archived["attempts"][0]["outcome"], "infeasible")
        self.assertEqual(archived["best"], 0)


def test_scoped_guard_metrics_share_the_archived_feasibility_verdict():
    from aster.core import Constraint, Objective
    case = replace(build_case(), frequency_ghz=(5., 8.),
        constraints=[Constraint("low", "s11", "<=", -15., band_ghz=(5.,6.)),
                     Constraint("high", "s11", "<=", -10., band_ghz=(7.,8.))],
        objectives=[Objective("gain", "peak_gain", "maximize")])
    row = dict(case=case.case_id, run_id="real-1", status="COMPLETED",
               metrics={"low": -18., "high": -12., "gain": 7.})
    result = hypervolume_progress([row], case=case)
    assert result["attempts"][0]["outcome"] == "eligible" and result["best"] > 0
