"""Persist study proposals and score explicitly linked, compatible measured outcomes."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import json
import math
from statistics import fmean
import sqlite3

import numpy as np

from .metrics import _volume, normalisation_from_case


def value_metric(kind):
    return "marginal_feasible_hv" if kind == "geometry" else "requested_evidence_closed"


def closure(report, kind, frequency):
    if kind == "frequency":
        return any(abs(f-frequency) <= 1e-8 for f in report["band"]["supported_frequencies_ghz"])
    if kind == "coverage":
        coverage = report["coverage"]
        return not coverage.get("reason") and any(
            abs(r["frequency_ghz"]-frequency) <= 1e-8 and r["status"] in {"FAIL", "SAMPLED_PASS"}
            for r in coverage["rows"])
    # One independently measured repeat or one measured interaction corner.
    return report["complete"]


class ActionFeedback:
    """The reservation key remains the scheduler's existing action ID.

    A proposal may reappear before execution. Freeze the first quote per kind
    and bind the observation to both ID and kind (several actions can request
    the same geometry). SQLite transactions keep concurrent planner retries safe.
    """
    def __init__(self, path, profile_id, builder_hash, *, record=True):
        self.path = Path(path) if path is not None else None
        self.record = record
        self.scope = json.dumps([profile_id, builder_hash])
        self.quotes = {}
        self.outcomes = []
        if path is None or not record and not self.path.is_file():
            return
        location = self.path if record else self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(location, uri=not record)) as db, db:
            if record:
                db.execute("""CREATE TABLE IF NOT EXISTS study_quotes (
                scope TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
                quote TEXT NOT NULL, outcome TEXT, PRIMARY KEY(scope,id,kind))""")
            elif not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='study_quotes'").fetchone():
                return
            for aid, kind, quote in db.execute("SELECT id,kind,quote FROM study_quotes WHERE scope=?", (self.scope,)):
                self.quotes[aid, kind] = json.loads(quote)

    def reconcile(self, rows, reports, case, *, supplementary=()):
        if not self.quotes:
            return
        measured = {r["run_id"]: r for r in reports}
        linked = [r for r in rows if r["run_id"] in measured
                  and (r.get("study_action_id"), r.get("action_kind")) in self.quotes
                  and not (r.get("cache_hit") or r.get("cached") or r.get("timing_evidence") == "cached_or_unverified_job_timing")]
        # Ambiguous links are ineligible; one physical solve can receive one credit.
        counts = {}
        for r in linked:
            key = (r["study_action_id"], r["action_kind"])
            counts[key] = counts.get(key, 0) + 1
        # Absolute HV uses the case's fixed ideal/worst anchors for every call.
        # Incomplete or guard-rejected rows cannot establish a feasible front.
        candidates = [r for r in rows if r["run_id"] not in supplementary and r["run_id"] in measured and measured[r["run_id"]]["complete"]
                      and measured[r["run_id"]]["sampled_pass"]]
        for row in linked:
            aid, kind = row["study_action_id"], row["action_kind"]
            quote = self.quotes[aid, kind]
            rid = row["run_id"]
            report = measured[rid]
            if counts[aid,kind] != 1 or quote["params"] != row["params"]:
                continue
            if rid in quote["known_runs"] and (kind not in {"frequency","coverage"} or rid != quote["anchor_run_id"]):
                continue
            if kind in {"frequency","coverage"} and rid != quote["anchor_run_id"] and row.get("action_parent_run_id") != quote["anchor_run_id"]:
                continue
            if kind == "geometry":
                value = self.geometry_gain(row, report, candidates, quote, case)
            else:
                value = int(closure(report, kind, quote["frequency_ghz"]))
            seconds = row.get("action_seconds")
            if seconds is None and kind in {"geometry", "interaction", "tolerance"}:
                seconds = row.get("total_seconds")
            if type(seconds) not in (int,float) or not math.isfinite(seconds) or seconds <= 0:
                seconds = None
            self.outcomes.append({"action_id": aid, "run_id": rid, "kind": kind,
                "value_metric": value_metric(kind), "expected_value": quote["expected_value"],
                "observed_value": value, "estimated_seconds": quote["estimated_seconds"],
                "actual_seconds": seconds, "frequency_ghz": quote["frequency_ghz"],
                "anchor_run_id": quote["anchor_run_id"]})

    @staticmethod
    def geometry_gain(row, report, candidates, quote, case):
        if not report["complete"]:
            return None
        if not report["sampled_pass"]:
            return 0.
        # A geometry may finish after another member of the same batch. Credit
        # only the extra HV as of actual completion. Prior plan members with no
        # recorded completion order cannot be given individual overlapping credit.
        from datetime import datetime, timezone

        def completion_key(r):
            time = r.get("finished_utc") or r.get("completed_utc") or r.get("ended_utc") or r.get("updated_utc")
            try:
                stamp = datetime.fromisoformat(str(time).replace("Z","+00:00"))
                if stamp.tzinfo is not None:
                    return stamp.astimezone(timezone.utc), r["run_id"]
            except ValueError:
                pass
            return None

        before = []
        if not set(quote["known_feasible"]).issubset({r["run_id"] for r in candidates}):
            return None
        order = completion_key(row)
        for other in candidates:
            if other["run_id"] == row["run_id"]:
                continue
            if other["run_id"] not in quote["known_runs"]:
                other_order = completion_key(other)
                if order is None or other_order is None:
                    return None
                if other_order >= order:
                    continue
            before.append(other)
        keys = [o.kind for o in case.objectives]
        signs = np.array([-1. if o.direction == "maximize" else 1. for o in case.objectives])
        scaling = normalisation_from_case(case, keys)
        scaling.bounded = False
        reference = np.ones(len(keys))
        vectors = [scaling.scale(signs * [r["metrics"][k] for k in keys]) for r in [*before, row]]
        try:
            return max(0., _volume(vectors, reference) - _volume(vectors[:-1], reference))
        except ImportError:
            # More than two objectives need the optional HV backend.
            return None

    def forecast(self, kind):
        values = [r["observed_value"] for r in self.outcomes if r["kind"] == kind and r["observed_value"] is not None]
        # Three attributed actions are required before changing priorities.
        # A geometry gain of one normalized HV unit earns full utility; one
        # verified request does likewise. User action weights set their tradeoff.
        normalized = [min(1., v) for v in values]
        calibrated = len(values) >= 3
        return {"value_metric": value_metric(kind), "samples": len(values),
                "basis": "measured_history" if calibrated else "heuristic_warmup",
                "expected_value": fmean(values) if calibrated else None,
                "priority_factor": (2 + sum(normalized))/(2 + len(values)) if calibrated else 1.}

    def save(self, actions, reports):
        if self.path is None or not self.record:
            return
        known = sorted(r["run_id"] for r in reports)
        feasible = sorted(r["run_id"] for r in reports if r["complete"] and r["sampled_pass"])
        with closing(sqlite3.connect(self.path)) as db, db:
            for a in actions:
                quote = {"params": a["params"], "anchor_run_id": a["run_id"], "frequency_ghz": a["frequency_ghz"],
                         "expected_value": a["forecast"]["expected_value"], "value_metric": a["forecast"]["value_metric"],
                         "estimated_seconds": a["estimated_seconds"], "priority": a["priority"],
                         "known_runs": known, "known_feasible": feasible}
                db.execute("INSERT OR IGNORE INTO study_quotes(scope,id,kind,quote) VALUES(?,?,?,?)",
                           (self.scope, a["id"], a["kind"], json.dumps(quote, allow_nan=False)))
            for outcome in self.outcomes:
                db.execute("UPDATE study_quotes SET outcome=? WHERE scope=? AND id=? AND kind=?",
                           (json.dumps(outcome, allow_nan=False), self.scope, outcome["action_id"], outcome["kind"]))
