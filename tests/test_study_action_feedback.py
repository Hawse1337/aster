import argparse
from contextlib import closing
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aster.design_study import cli, run_cli
from test_design_study import setup_study, row


class ActionFeedbackTests(unittest.TestCase):
    def test_cli_quotes_and_scores_requested_failed_coverage_at_exact_frequency(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            study = setup_study()
            original = row(study)
            original["coverage_snapshots"] = original["coverage_snapshots"][:1]
            (root/"profile.json").write_text(json.dumps(study.profile))
            ledger = root/"ledger.sqlite"

            def plan(rows, number):
                history, output = root/"history.json", root/f"result-{number}.json"
                history.write_text(json.dumps({"runs": rows}))
                parser = argparse.ArgumentParser()
                cli(parser)
                run_cli(parser.parse_args(["--profile", str(root/"profile.json"), "--history", str(history),
                    "--budget-seconds", "10", "--count","1", "--action-ledger",str(ledger),
                    "--output",str(output)]))
                return json.loads(output.read_text(encoding="utf-8"))

            first = plan([original], 1)
            request = first["actions"][0]
            self.assertEqual((request["kind"], request["frequency_ghz"]), ("coverage", 28))
            self.assertEqual(request["forecast"]["basis"], "heuristic_warmup")
            result = row(study, "check-28", horizon=1.)
            result.update(study_action_id=request["id"], action_kind="coverage",
                          action_parent_run_id="r1", action_seconds=12.)
            result["coverage_snapshots"] = result["coverage_snapshots"][1:2]
            second = plan([original, result], 2)
            event, = second["action_outcomes"]
            self.assertEqual((event["value_metric"],event["observed_value"],event["actual_seconds"]),
                             ("requested_evidence_closed",1,12.))
            self.assertEqual(event["estimated_seconds"], 10.)
            self.assertNotIn(request["id"], [a["id"] for a in second["actions"]])
            with closing(sqlite3.connect(ledger)) as db:
                stored = db.execute("SELECT outcome FROM study_quotes WHERE id=?",(request["id"],)).fetchone()
                self.assertEqual(json.loads(stored[0]), event)
            self.assertEqual(plan([original, {**result,"source":"PREDICTED"}],3)["action_outcomes"], [])
            self.assertEqual(plan([original, {**result,"action_parent_run_id":"other"}],4)["action_outcomes"], [])
            other = row(study,"wrong-frequency")
            other.update(study_action_id=request["id"], action_kind="coverage",action_parent_run_id="r1")
            other["coverage_snapshots"] = other["coverage_snapshots"][2:]
            self.assertEqual(plan([original,other],5)["action_outcomes"][0]["observed_value"], 0)

    def test_sequential_completed_geometries_calibrate_after_three_measured_values(self):
        with TemporaryDirectory() as tmp:
            study = setup_study(objectives=["min_realized_gain_dbi"])
            ledger = Path(tmp)/"quotes.sqlite"
            history = [row(study, "baseline", horizon=7)]
            options = dict(budget_seconds=1000, count=1, action_ledger=ledger)
            for i, gain in enumerate([8.,8.,8.]):
                action = study.plan(history, **options)["actions"][0]
                self.assertEqual(action["kind"], "geometry")
                self.assertEqual(action["forecast"]["basis"], "heuristic_warmup")
                completed = row(study, f"g-{i}", params=action["params"], horizon=gain)
                completed.update(action_kind="geometry", study_action_id=action["id"],
                                 completed_utc=f"2026-11-22T10:00:0{i}Z", total_seconds=121.)
                history.append(completed)
            calibrated = study.plan(history, **options)
            outcomes = calibrated["action_outcomes"]
            self.assertEqual([o["observed_value"] for o in outcomes], [1.,0.,0.])
            forecast = calibrated["actions"][0]["forecast"]
            self.assertEqual(forecast["samples"], 3)
            self.assertEqual(forecast["basis"], "measured_history")
            self.assertLess(forecast["priority_factor"], 1.)
            self.assertAlmostEqual(forecast["expected_value"], 1/3)
            self.assertEqual(calibrated["action_outcomes"],study.plan(history,**options)["action_outcomes"])
            self.assertFalse(study.plan([{**r,"cache_hit":True} for r in history], **options)["action_outcomes"])

    def test_parallel_marginal_and_no_double_credit_with_tied_objective_values(self):
        with TemporaryDirectory() as tmp:
            study = setup_study(objectives=["min_realized_gain_dbi"])
            ledger = Path(tmp)/"quotes.sqlite"
            history = [row(study, "baseline", horizon=7)]
            kwargs = dict(budget_seconds=1000, count=2, action_ledger=ledger)
            requests = study.plan(history, **kwargs)["actions"]
            self.assertEqual([a["kind"] for a in requests], ["geometry","geometry"])
            for i, request in enumerate(requests):
                found = row(study,f"after-{i}",params=request["params"],horizon=8.)
                found.update(action_kind="geometry",study_action_id=request["id"],
                             completed_utc=f"2026-11-22T11:00:0{1-i}Z")
                history.append(found)
            result = study.plan(history,**kwargs)
            self.assertEqual([o["observed_value"] for o in result["action_outcomes"]], [0.,1.])
            del history[1]["completed_utc"]
            self.assertEqual([o["observed_value"] for o in study.plan(history,**kwargs)["action_outcomes"]], [None,None])

    def test_preview_reads_calibration_without_writing_quotes(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"study_actions.sqlite"
            study = setup_study(objectives=["min_realized_gain_dbi"])
            history = [row(study)]
            options = dict(action_ledger=path, budget_seconds=1000, count=1)
            study.plan(history, record_actions=False, **options)
            self.assertFalse(path.exists())
            action = study.plan(history, **options)["actions"][0]
            record = row(study, "measured", params=action["params"], horizon=9)
            record.update(study_action_id=action["id"], action_kind="geometry")
            before = path.read_bytes()
            preview = study.plan([*history, record], record_actions=False, **options)
            self.assertEqual(preview["actions"][0]["forecast"]["samples"], 1)
            self.assertEqual(preview["action_outcomes"][0]["observed_value"], 2)
            self.assertEqual(before, path.read_bytes())

    def test_frequency_matches_requested_row_even_when_other_band_samples_missing(self):
        with TemporaryDirectory() as tmp:
            study=setup_study(cost_seconds={"geometry":100,"frequency":8,"coverage":100})
            source=row(study)
            source["s11_points"] = [[26., -13.], [30., -13.]]
            kwargs=dict(action_ledger=Path(tmp)/"feedback.sqlite", budget_seconds=8, count=1)
            action=study.plan([source],**kwargs)["actions"][0]
            self.assertEqual(action["kind"],"frequency")
            found=row(study,"point")
            found.update(study_action_id=action["id"], action_kind="frequency",action_parent_run_id="r1",
                         action_seconds=6.,s11_points=[[action["frequency_ghz"],-2.]])
            self.assertEqual(study.plan([source,found],**kwargs)["action_outcomes"][0]["observed_value"],1)
