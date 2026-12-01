import copy
import json
import unittest
from importlib.util import find_spec

from aster.core import CaseSpec, Constraint, FamilySpec, Objective, ParamSpace, ParamSpec
from aster.optimize import Evaluation
from aster.strategy_comparison import Attempt, _demo, run_paired_comparison, summarize


class PairedComparisonTests(unittest.TestCase):
    def setUp(self):
        self.case = CaseSpec("pair", "pair", "demo", (24., 32.),
                             FamilySpec("pair", "synthetic", ParamSpace([
                                 ParamSpec("x", "", 0., 1., .5, integer_step=.01)])),
                             [Constraint("s11", "s11", "<=", -10.)],
                             [Objective("bw", "s11_bandwidth", "maximize"),
                              Objective("gain", "peak_gain", "maximize")])
        self.calls = []

    def perform(self, arm, phase, candidate, remaining):
        self.calls.append((arm, phase, candidate.candidate_id, remaining))
        x = candidate.params["x"]
        metrics = {"s11_bandwidth": 1+x, "peak_gain": 3-x, "s11": -12.}
        e = Evaluation(candidate.candidate_id, candidate.family_id, candidate.params,
                       metrics, True, run_id="r%d" % len(self.calls))
        return Attempt(e, 1., "MEASURED", phase == "verification")

    def run_pair(self, callback, **kwargs):
        config = dict(seconds=4., reserve_seconds=2., screening=2,
                      source="MEASURED", contract_id="profile-and-acceptance-digest-v1")
        return run_paired_comparison(self.case, callback, **{**config, **kwargs})

    def test_shared_screen_is_acquired_once_but_charged_equally(self):
        result = self.run_pair(self.perform)
        self.assertEqual([name for name, phase, *_ in self.calls if phase == "screening"], ["shared"] * 2)
        self.assertEqual(result["arms"]["nsga2"][:2], result["arms"]["bayesian"][:2])
        report = summarize(json.loads(json.dumps(result)), [0., 2., 3., 4.])
        for arm in report["arms"].values():
            self.assertEqual(arm["attempts"], 4)
            self.assertEqual(arm["charged_seconds"], 4.)
            self.assertEqual(arm["first_verified_pass_seconds"], 3.)
            self.assertGreater(arm["checkpoints"][1]["feasible_hv"], 0.)
            self.assertEqual(arm["checkpoints"][1]["verified_hv"], 0.)
            self.assertGreater(arm["checkpoints"][2]["verified_hv"], 0.)

    def test_failing_verification_and_screening_are_charged(self):
        def callback(arm, phase, c, cap):
            a = self.perform(arm, phase, c, cap)
            if phase == "verification" or len(self.calls) == 1:
                a.evaluation.status = "FAILED"
                # Stale metrics and feasible flags on an errored worker are common.
                return Attempt(a.evaluation, 1., "MEASURED")
            return a
        r = self.run_pair(callback)
        for arm in r["comparison"]["arms"].values():
            self.assertEqual(arm["charged_seconds"], 3.)
            self.assertEqual(arm["failed_attempts"], 2)
            self.assertIsNone(arm["first_verified_pass_seconds"])
            self.assertEqual(arm["checkpoints"][-1]["verified_hv"], 0.)

    def test_overruns_charge_full_cost_and_exclude_late_evidence(self):
        def late(arm, stage, c, cap):
            a = self.perform(arm, stage, c, cap)
            return Attempt(a.evaluation, 3. if stage == "verification" else 1., "MEASURED", stage == "verification")
        result = self.run_pair(late)
        for arm in result["comparison"]["arms"].values():
            self.assertEqual(arm["charged_seconds"], 5.)
            self.assertEqual(arm["overrun_seconds"], 1.)
            self.assertIsNone(arm["first_verified_pass_seconds"])

    def test_reject_mixed_sources_wrong_identity_invalid_time(self):
        for bad in ("source", "candidate_id", "duration"):
            def bad_call(arm, phase, c, cap):
                a = self.perform(arm, phase, c, cap)
                if bad == "candidate_id":
                    a.evaluation.candidate_id = "other"
                return Attempt(a.evaluation, float("nan") if bad == "duration" else 1.,
                               "ANALYTIC" if bad == "source" else "MEASURED")
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_pair(bad_call)

    def test_measured_source_cannot_override_analytic_origin_or_dry_id(self):
        for origin, rid in [({"source": "ANALYTIC"}, "native"), ({"dry_run": True}, "native"),
                            ({"mode": "dry"}, "native"), ({}, "dry-sim")]:
            def inconsistent(arm, phase, candidate, remaining):
                attempt = self.perform(arm, phase, candidate, remaining)
                attempt.evaluation.origin = origin
                attempt.evaluation.run_id = rid
                return attempt
            with self.subTest(origin=origin, rid=rid), self.assertRaisesRegex(ValueError, "provenance"):
                self.run_pair(inconsistent)
        result = self.run_pair(self.perform)
        changed = copy.deepcopy(result)
        changed["arms"]["nsga2"][-1]["origin"] = {"source": "ANALYTIC"}
        with self.assertRaisesRegex(ValueError, "provenance"):
            summarize(changed)
        for arm in result["arms"].values():
            for entry in arm:
                entry.pop("origin")  # existing ledgers remain readable
        self.assertEqual(summarize(result)["time_axis"], "serial_solver_seconds")

    def test_reject_different_initial_histories_or_reused_verification(self):
        r = self.run_pair(self.perform)
        changed = copy.deepcopy(r)
        changed["arms"]["bayesian"][0]["params"] = {}
        with self.assertRaisesRegex(ValueError, "screening"):
            summarize(changed)
        changed = copy.deepcopy(r)
        changed["arms"]["bayesian"][-1]["run_id"] = r["arms"]["nsga2"][-1]["run_id"]
        with self.assertRaisesRegex(ValueError, "reused"):
            summarize(changed)

    @unittest.skipUnless(find_spec("pymoo") and find_spec("sklearn"), "requires optimizer and surrogate extras")
    def test_exercises_real_proposal_backends_on_analytic_oracle(self):
        r = _demo(10., 2., 17)
        self.assertIn("nsga2", {row["method"] for row in r["arms"]["nsga2"]})
        self.assertIn("diverse_ei", {row["method"] for row in r["arms"]["bayesian"]})
        self.assertEqual(r["comparison"]["time_axis"], "modelled_seconds")
        self.assertEqual([a["charged_seconds"] for a in r["comparison"]["arms"].values()], [10., 10.])
