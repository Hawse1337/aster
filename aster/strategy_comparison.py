"""Paired, serial comparison of search policies on a fixed solver-time budget.

The caller owns the guarded executor and full verification protocol. A callback
returns the actual charged seconds for every attempt, including failed attempts.
The initial screening archive is acquired once and charged equally to both arms.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from .core import Candidate, CaseSpec, Constraint, ParamSpace, ParamSpec, latin_hypercube
from .design_history import is_real_run
from .metrics import Normalisation, _volume, normalisation_from_case
from .optimize import Evaluation, evaluate_constraints, pareto_archive, requirement_value
from .optimizer.portfolio import PORTFOLIO_METHODS

ARMS = ("nsga2", "bayesian")
CHALLENGERS = {"bayesian"} | PORTFOLIO_METHODS
SOURCES = ("MEASURED", "ANALYTIC")


@dataclass(frozen=True)
class Attempt:
    evaluation: Evaluation
    seconds: float
    source: str
    # True only when the declared full verification protocol passed.
    acceptance_passed: bool = False


def _check_source(source, row):
    origin = row.get("origin", {})
    if not isinstance(origin, dict):
        raise ValueError("invalid attempt origin")
    if (row.get("source") != source or row.get("status") == "PREDICTED"
            or str(origin.get("source", "")).upper() == "PREDICTED"):
        raise ValueError("attempt source does not match the comparison")
    if source == "MEASURED":
        if not is_real_run(row) or not is_real_run(origin):
            raise ValueError("measured attempt has conflicting evidence provenance")
        if row.get("status") == "COMPLETED" and (
                not isinstance(row.get("run_id"), str) or not row["run_id"].strip()):
            raise ValueError("completed measurement requires its run ID")
    elif (origin.get("is_prediction") or str(origin.get("source", "ANALYTIC")).upper() != "ANALYTIC"
          or str(origin.get("mode", "")).lower() == "real"):
        raise ValueError("analytic attempt has conflicting evidence provenance")


def _positive(value, name):
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return float(value)


def _signed_constraints(case, entry):
    margins = []
    for c in case.constraints:
        gap = requirement_value(entry.metrics, c) - c.target
        delta = -gap if c.operator == ">=" else abs(gap) if c.operator == "==" else gap
        margins.append(delta / c.violation_scale)
    return margins


def _scores(case, entry, norm):
    values = entry.objective_values(case.objectives)
    if None in values:
        return None
    signed = [v if o.direction == "minimize" else -v for v, o in zip(values, case.objectives)]
    return norm.scale(np.asarray(signed)).tolist()


class _Arm:
    def __init__(self, name, case, evaluate, norm, source, search_limit, max_attempts):
        self.name, self.case, self.callback = name, case, evaluate
        self.norm, self.source, self.limit = norm, source, search_limit
        self.max_attempts = max_attempts
        self.spent = 0.
        self.events = []
        self.cache = {}
        self.method = "lhs"

    def evaluate(self, candidate):
        cached = self.cache.get(candidate.candidate_id)
        return cached if cached is not None else self.take(candidate, "search")

    def take(self, candidate, stage):
        cap = self.limit - self.spent
        if cap <= 1.e-9 or (stage == "search" and len(self.cache) >= self.max_attempts):
            raise _TimeLimit
        attempt = self.callback(self.name, stage, candidate, cap)
        e = attempt.evaluation
        seconds = _positive(attempt.seconds, "attempt.seconds")
        origin = {key: deepcopy(e.origin[key]) for key in
                  ("source", "dry_run", "is_prediction", "mode", "run_id", "fidelity", "guard_run_id")
                  if key in e.origin}
        _check_source(self.source, {"source": attempt.source, "status": e.status,
                                    "origin": origin, "run_id": e.run_id})
        if e.candidate_id != candidate.candidate_id or e.params != candidate.params or e.family_id != candidate.family_id:
            raise ValueError("executor returned a different candidate")
        if e.run_id and any(prior["run_id"] == e.run_id for prior in self.events):
            raise ValueError("independent attempts must have distinct run IDs")
        if not isinstance(attempt.acceptance_passed, bool) or (attempt.acceptance_passed and stage != "verification"):
            raise ValueError("acceptance_passed is reserved for full verification")
        self.spent += seconds
        on_time = seconds <= cap + 1.e-9
        scores = _scores(self.case, e, self.norm)
        feasible, violations, total = evaluate_constraints(e.metrics, self.case)
        eligible = bool(on_time and scores is not None and e.status == "COMPLETED" and e.feasible and feasible)
        proposal = candidate.origin.get("search_proposal", self.method) if stage == "search" else self.method
        row = {"stage": stage, "method": proposal, "candidate_id": e.candidate_id,
               "params": dict(e.params), "run_id": e.run_id, "status": e.status, "source": self.source,
               "origin": origin, "seconds": seconds, "end_seconds": self.spent, "within_allocation": on_time,
               "metrics": {k: v if v is not None and math.isfinite(v) else None for k, v in e.metrics.items()},
               "feasible": eligible, "scaled": scores if eligible else None,
               "accepted": eligible and attempt.acceptance_passed}
        self.events.append(row)
        # Do not present incomplete, failed or late evidence to either optimizer.
        if not on_time or e.status != "COMPLETED":
            result = replace(e, metrics={}, feasible=False, total_violation=1e3, status="INELIGIBLE")
        else:
            result = replace(e, feasible=eligible, violations=violations, total_violation=total)
        if self.source == "ANALYTIC":
            result = replace(result, origin={**result.origin, "source":"ANALYTIC"})
        if stage != "verification":
            self.cache[e.candidate_id] = result
        return result


class _TimeLimit(Exception):
    pass


def _common_points(case, domain, count, seed):
    if domain is None:
        return latin_hypercube(case.family.param_space, count, seed=seed)
    from .coverage_search import plan_screen
    points, _ = plan_screen(domain, count, seed)
    return points


def _bayes(arm, seed, batch, max_attempts, method, domain=None):
    from .surrogate.backends import select_batch

    case = arm.case
    space = case.family.param_space
    encode = domain.to_unit if domain is not None else space.to_vector
    decode = domain.sample if domain is not None else space.from_vector
    for iteration in range(max_attempts):
        if arm.spent >= arm.limit or len(arm.cache) >= max_attempts:
            break
        rows = [e for e in arm.cache.values() if e.status == "COMPLETED"
                and _scores(case, e, arm.norm) is not None
                and all(requirement_value(e.metrics, c) is not None for c in case.constraints)
                and (e.feasible or any(g > 0 for g in _signed_constraints(case, e)))]
        points = []
        arm.method = "lhs_cold_start"
        if len(rows) >= 2:
            x = [encode(e.params) for e in rows]
            training_ids = {e.candidate_id for e in rows}
            excluded = [encode(e.params) for e in arm.cache.values() if e.candidate_id not in training_ids]
            result = select_batch(x, [_scores(case, e, arm.norm) for e in rows],
                                  [(0., 1.)] * len(space), count=batch, method=method, seed=seed + iteration,
                                  reference_point=[1.] * len(case.objectives),
                                  constraint_obs=[_signed_constraints(case, e) for e in rows],
                                  pending_X=excluded or None)
            for vector in result.points:
                try:
                    points.append(decode(vector))
                except ValueError:
                    continue
            arm.method = result.method
        admitted = 0
        for params in points:
            candidate = case.make_candidate(params)
            if candidate.candidate_id not in arm.cache and len(arm.cache) < max_attempts:
                arm.take(candidate, "search")
                admitted += 1
        if admitted:
            continue
        if points:
            arm.method = "lhs_duplicate_recovery"
        before = len(arm.cache)
        for params in _common_points(case, domain, max(len(domain.anchors) if domain else 0, 12, batch*4),
                                     seed+1+iteration):
            c = case.make_candidate(params)
            if c.candidate_id not in arm.cache:
                arm.take(c, "search")
            if len(arm.cache) >= min(max_attempts, before + batch):
                break
        if len(arm.cache) == before:
            break


def run_paired_comparison(case: CaseSpec, evaluate, *, seconds, reserve_seconds, contract_id,
                          source, seed=17, screening=4, batch=2, max_attempts=100,
                          bayes_method="auto", challenger="bayesian", search_options=None, design_space=None):
    """Run the same case and cost contract in both arms. No AEDT is opened here.

    evaluate(arm, stage, candidate, remaining_stage_seconds) -> Attempt. The
    executor must enforce this timeout and include actual charged solver time for
    failures. Exceptions are propagated because their cost is unknown. A late
    result is charged in full and excluded from the timed score.
    """
    from .optimizer.nsga2 import run_nsga2
    from .optimizer.portfolio import run_portfolio, validate_portfolio
    from .search_space import SearchSpace

    case.validate()
    if challenger not in CHALLENGERS:
        raise ValueError(f"challenger must be one of {sorted(CHALLENGERS)}")
    if challenger == "bayesian" and search_options:
        raise ValueError("legacy bayesian arm takes bayes_method; portfolio search_options apply to named challengers")
    seconds, reserve = _positive(seconds, "seconds"), _positive(reserve_seconds, "reserve_seconds")
    if (reserve >= seconds or source not in SOURCES or not isinstance(contract_id, str) or not contract_id.strip()
            or screening < 2 or batch < 1 or max_attempts <= screening or not case.objectives):
        raise ValueError("invalid comparison contract, budget or screening/batch size")
    policy = dict(search_options or {})
    if challenger != "bayesian":
        if "batch_size" in policy and policy["batch_size"] != batch:
            raise ValueError("challenger batch_size must match the comparison batch")
        policy["batch_size"] = batch
        validate_portfolio(case, challenger, policy)
    norm = normalisation_from_case(case, [o.kind for o in case.objectives])
    norm.bounded = False
    search_limit = seconds - reserve
    domain = SearchSpace(case.family.param_space, design_space) if design_space is not None else None
    shared = _Arm("shared", case, evaluate, norm, source, search_limit, max_attempts)
    if domain is not None:
        shared.method = "stratified_maximin"
    try:
        for params in _common_points(case, domain, screening, seed):
            candidate = case.make_candidate(params)
            if candidate.candidate_id not in shared.cache:
                shared.take(candidate, "screening")
    except _TimeLimit:
        pass
    arms = {}
    for name in ("nsga2", challenger):
        arm = _Arm(name, case, evaluate, norm, source, search_limit, max_attempts)
        arm.events, arm.cache, arm.spent = deepcopy(shared.events), shared.cache.copy(), shared.spent
        try:
            if arm.spent < search_limit and name == "nsga2":
                arm.method = "nsga2"
                # Reuse the common measurements if NSGA re-requests an LHS seed.
                run_nsga2(case, arm, seed=seed, pop_size=max(4, batch * 2),
                          generations=max_attempts, budget=max_attempts,
                          initial_params=[e.params for e in shared.cache.values()], space=domain)
            elif arm.spent < search_limit and name == "bayesian":
                _bayes(arm, seed, batch, max_attempts, bayes_method, domain)
            elif arm.spent < search_limit:
                arm.method = name
                run_portfolio(case, arm, method=name, budget=max_attempts-len(shared.cache),
                              generations=max_attempts, pop_size=max(4, batch*2), seed=seed,
                              initial_entries=shared.cache.values(), observation_source=source, options=policy,
                              space=domain)
        except _TimeLimit:
            pass
        arm.limit = min(seconds, arm.spent + reserve)
        pool = [e for e in arm.cache.values() if e.feasible]
        front = {e.candidate_id for e in pareto_archive(pool, case.objectives)}
        # Identical deterministic promotion policy. Prefer the nominal front,
        # breaking ties by the candidate's standalone hypervolume.
        def rank(e):
            score = _scores(case, e, norm)
            return (e.candidate_id not in front, -_volume([score], [1.] * len(score)), e.candidate_id)
        arm.method = "full_verification"
        for e in sorted(pool, key=rank):
            if arm.spent >= arm.limit - 1.e-9:
                break
            arm.take(case.make_candidate(e.params), "verification")
        arms[name] = arm.events
    contract = {"case": case.case_id, "family": case.family.family_id, "frequency_ghz": list(case.frequency_ghz),
                "parameters": [asdict(p) for p in case.family.param_space], "objectives": [asdict(o) for o in case.objectives],
                "constraints": [asdict(c) for c in case.constraints], "contract_id": contract_id,
                "source": source, "seconds": seconds, "reserve_seconds": reserve, "seed": seed, "batch": batch,
                "screening": screening, "max_attempts": max_attempts, "challenger": challenger,
                "scale": norm.to_dict(), "reference": [1.] * len(case.objectives)}
    if challenger == "bayesian":
        contract["bayes_method"] = bayes_method
    else:
        contract["search_options"] = policy
    if design_space is not None:
        contract["design_space"] = deepcopy(design_space)
    ledger = {"schema": "paired-solver-budget-v1", "contract": contract, "arms": arms}
    return {**ledger, "comparison": summarize(ledger)}

def summarize(ledger, checkpoints=None):
    """Score the recorded arms at identical solver-second checkpoints.

    Only observations from those arms are used. This report does not infer
    unmeasured alternatives from other campaigns.
    """
    challenger = ledger.get("contract", {}).get("challenger", "bayesian")
    if (ledger.get("schema") != "paired-solver-budget-v1" or challenger not in CHALLENGERS
            or set(ledger["arms"]) != {"nsga2",challenger}):
        raise ValueError("expected a paired comparison ledger")
    spec = ledger["contract"]
    budget = _positive(spec["seconds"], "seconds")
    reserve = _positive(spec["reserve_seconds"], "reserve_seconds")
    source = spec["source"]
    if source not in SOURCES or reserve >= budget:
        raise ValueError("invalid source or allocation")
    checkpoints = sorted(set([budget / 4, budget / 2, 3 * budget / 4, budget]
                             if checkpoints is None else checkpoints))
    if not checkpoints or any(not math.isfinite(t) or t < 0 or t > budget for t in checkpoints):
        raise ValueError("checkpoints must lie inside the budget")
    ref = spec["reference"]
    space = ParamSpace([ParamSpec(**p) for p in spec["parameters"]])
    if "design_space" in spec:
        from .search_space import SearchSpace
        validate = SearchSpace(space, spec["design_space"]).canonical
    else:
        validate = space.validate
    constraints = [Constraint(**c) for c in spec["constraints"]]
    norm = Normalisation(**spec["scale"], bounded=False)
    if (len(ref) != len(spec["objectives"]) or len(norm.ideal) != len(ref)
            or len(norm.worst) != len(ref) or not all(r == 1. for r in ref)):
        raise ValueError("invalid reference or objective scales")
    reports, common_screens, used_ids = {}, None, set()
    for name, events in ledger["arms"].items():
        screens = [r for r in events if r["stage"] == "screening"]
        if common_screens is not None and common_screens != screens:
            raise ValueError("paired arms do not share screening evidence")
        common_screens = screens
        elapsed, stage_order, phase_limit = 0., 0, budget - reserve
        first_pass, nominal, validated = None, [], []
        history = [(0., 0., 0.)]
        observed_ids, candidates, feasible_ids, verified_ids = set(), set(), set(), set()
        for row in events:
            stage = row["stage"]
            _check_source(source, row)
            if stage not in ("screening", "search", "verification"):
                raise ValueError("unknown stage")
            order = ("screening", "search", "verification").index(stage)
            if order < stage_order:
                raise ValueError("invalid phase order")
            if order == 2 and stage_order < 2:
                phase_limit = min(budget, elapsed + reserve)
            stage_order = order
            if elapsed >= phase_limit - 1.e-9:
                raise ValueError("attempt started after its allocation")
            elapsed += _positive(row["seconds"], "attempt duration")
            if (not math.isclose(elapsed, row["end_seconds"], rel_tol=0., abs_tol=1.e-7)
                    or row["within_allocation"] != (elapsed <= phase_limit + 1.e-9)):
                raise ValueError("inconsistent completion time or deadline")
            rid, cid = row["run_id"], row["candidate_id"]
            checked = validate(row["params"])
            if row["params"] != checked or cid != Candidate(spec["family"], checked).candidate_id:
                raise ValueError("recorded parameters do not match candidate identity")
            if rid and (rid in observed_ids or (order and rid in used_ids)):
                raise ValueError("measurement run ID reused across independent attempts")
            if rid:
                observed_ids.add(rid)
                if order:
                    used_ids.add(rid)
            if order < 2:
                if cid in candidates:
                    raise ValueError("duplicate geometry in search")
                candidates.add(cid)
            elif cid not in feasible_ids or cid in verified_ids:
                raise ValueError("verification must use one of the arm's feasible designs")
            else:
                verified_ids.add(cid)
            if not isinstance(row["accepted"], bool) or not isinstance(row["feasible"], bool):
                raise ValueError("expected boolean acceptance and feasibility")
            if row["accepted"] and (order != 2 or not row["feasible"]):
                raise ValueError("verified pass requires a feasible verification")
            if row["feasible"]:
                scores = np.asarray(row["scaled"], dtype=float)
                if (row["status"] != "COMPLETED" or not row["within_allocation"]
                        or scores.shape != (len(ref),) or not np.all(np.isfinite(scores))):
                    raise ValueError("invalid feasible evidence")
                metrics = row["metrics"]
                values = [metrics.get(o["id"], metrics.get(o["kind"])) for o in spec["objectives"]]
                if (any(v is None or not math.isfinite(v) for v in values)
                        or not evaluate_constraints(metrics, SimpleNamespace(constraints=constraints))[0]):
                    raise ValueError("claimed feasible result lacks objective or constraint evidence")
                expected = norm.scale([v if o["direction"] == "minimize" else -v
                                       for o, v in zip(spec["objectives"], values)])
                if not np.allclose(scores, expected, atol=1e-12, rtol=1e-12):
                    raise ValueError("stored objective scores disagree with the declared scale")
                if order < 2:
                    feasible_ids.add(cid)
                    nominal.append(scores)
                elif row["accepted"]:
                    validated.append(scores)
                    if first_pass is None:
                        first_pass = elapsed
            history.append((elapsed, _volume(nominal, ref), _volume(validated, ref)))
        curve = []
        for t in checkpoints:
            _, hv, vhv = next(p for p in reversed(history) if p[0] <= t)
            curve.append({"seconds": t, "feasible_hv": hv, "verified_hv": vhv})
        reports[name] = {"attempts": len(events), "charged_seconds": elapsed, "overrun_seconds": max(0., elapsed - budget),
                         "late_attempts": sum(not r["within_allocation"] for r in events),
                         "failed_attempts": sum(r["status"] != "COMPLETED" for r in events),
                         "first_verified_pass_seconds": first_pass, "checkpoints": curve}
    return {"source": source, "time_axis": "serial_solver_seconds" if source == "MEASURED" else "modelled_seconds",
            "shared_screening_charged_to_each_arm": True, "arms": reports}


def _demo(seconds, reserve, seed, challenger="bayesian"):
    from .core import Constraint, FamilySpec, Objective, ParamSpace, ParamSpec

    space = ParamSpace([ParamSpec("u", "", 0., 1., .5, integer_step=.001),
                        ParamSpec("v", "", 0., 1., .5, integer_step=.001)])
    case = CaseSpec("analytic", "analytic", "analytic", (1., 2.), FamilySpec("analytic", "synthetic", space),
                    [Constraint("matching", "s11", "<=", -10.)],
                    [Objective("gain", "peak_gain", "maximize"), Objective("bw", "s11_bandwidth", "maximize")])

    def evaluate(arm, stage, candidate, cap):
        u, v = candidate.params["u"], candidate.params["v"]
        verify = stage == "verification"
        cost = 2. if verify else 1.
        metrics = {"peak_gain": 8 - 8*(u-.2)**2 - (v-.6)**2,
                   "s11_bandwidth": 4 - 3*(u-.8)**2 - (v-.4)**2,
                   "s11": -13 + 4*(u+v-1)**2 + (0.5 if verify else 0.)}
        ok, violations, total = evaluate_constraints(metrics, case)
        status = "COMPLETED" if cap >= cost else "TIMEOUT"
        entry = Evaluation(candidate.candidate_id, candidate.family_id, candidate.params,
                           metrics if status == "COMPLETED" else {}, ok, violations, total, status=status)
        return Attempt(entry, min(cap, cost), "ANALYTIC", verify and ok and status == "COMPLETED")

    return run_paired_comparison(case, evaluate, seconds=seconds, reserve_seconds=reserve, seed=seed,
                                 contract_id="analytic-v1", source="ANALYTIC", bayes_method="diverse_ei",
                                 challenger=challenger)


def cli(parser: argparse.ArgumentParser):
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="run the analytic example; uses modeled durations")
    mode.add_argument("--report", type=Path, help="replay a paired comparison JSON written by this runner")
    parser.add_argument("--seconds", type=float, default=18.)
    parser.add_argument("--reserve-seconds", type=float, default=4.)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--challenger", choices=sorted(CHALLENGERS),
                        help="policy to compare against NSGA-II in the analytic demo")
    parser.add_argument("--output", type=Path, help="write full JSON (demo) or checkpoint summary (report)")


def run_cli(args):
    challenger = getattr(args, "challenger", None)
    if args.report and challenger is not None:
        raise ValueError("report uses the strategy names recorded in the comparison")
    try:
        result = (_demo(args.seconds, args.reserve_seconds, args.seed, challenger or "bayesian") if args.demo else
                  summarize(json.loads(args.report.read_text(encoding="utf-8"))))
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    if args.output:
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    else:
        print(json.dumps(result.get("comparison", result), ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cli(parser)
    try:
        raise SystemExit(run_cli(parser.parse_args()))
    except (ImportError, KeyError, ValueError, TypeError, OSError) as exc:
        parser.exit(2, f"{exc}\n")
