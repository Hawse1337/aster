"""Budgeted fine search using measured screening observations and a guarded executor.

BO and MOEA/D operate in the same encoding used to decode proposals. Constraints
are signed and scaled, objective columns are in minimisation order. Only new
executor calls enter the search archive, including unsuccessful calls.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
import math

import numpy as np

from ..design_history import is_real_run
from ..learning_contract import constraint_values
from ..optimize import Evaluation, scoped_metrics
from ..surrogate import backends


BO_METHODS = {"qlognehvi", "qlognparego", "multi_trust_region"}
PORTFOLIO_METHODS = BO_METHODS | {"auto", "moead"}


def _use_evolution(case, options):
    kinds = [p.kind for p in case.family.param_space]
    return ("choice" in kinds or kinds.count("int") > len(kinds)/2
            or options.get("evaluation_cost") == "cheap" or len(case.objectives) == 1)


def validate_portfolio(case, method, options=None, *, check_backend=True):
    if method not in PORTFOLIO_METHODS or not case.objectives:
        raise ValueError("portfolio search requires a supported method and at least one objective")
    options = {} if options is None else options
    if not isinstance(options, Mapping) or set(options) - {"evaluation_cost", "batch_size", "weights", "reference_point"}:
        raise ValueError("unknown portfolio search options")
    cost = options.get("evaluation_cost", "expensive")
    if cost not in ("cheap", "expensive"):
        raise ValueError("evaluation_cost must be cheap or expensive")
    batch = options.get("batch_size", 2)
    if type(batch) is not int or batch < 1:
        raise ValueError("batch_size must be a positive integer")
    for key in ("weights", "reference_point"):
        if key not in options:
            continue
        values = options[key]
        if (not isinstance(values, (list, tuple)) or len(values) != len(case.objectives)
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
            raise ValueError(f"{key} must specify a finite value for each objective")
    weights = options.get("weights")
    if weights is not None and (min(weights) < 0 or sum(weights) <= 0 or
                                method not in {"auto", "qlognparego"}):
        raise ValueError("weights require auto or qlognparego and a nonnegative, nonzero vector")
    if "reference_point" in options and (method in {"qlognparego", "moead"} or weights is not None):
        raise ValueError("reference_point applies only to hypervolume acquisition")
    categorical = any(p.kind == "choice" for p in case.family.param_space)
    if categorical and method in BO_METHODS:
        raise ValueError("continuous GP acquisition cannot order nominal choices; select auto or moead")
    if len(case.objectives) < 2 and method in BO_METHODS:
        raise ValueError("multi-objective acquisition requires at least two objectives")
    if method == "auto" and _use_evolution(case, options) and (weights is not None or "reference_point" in options):
        raise ValueError("auto selects evolution for this case; remove acquisition-only options")
    if check_backend and method in BO_METHODS and not backends.available_methods()["qlognehvi"]:
        raise RuntimeError(f"{method} requires Torch and BoTorch")


@dataclass
class _Observation:
    x: np.ndarray
    y: np.ndarray
    g: np.ndarray

    @property
    def violation(self):
        return float(np.maximum(self.g, 0).sum())


def _eligible_source(row, source):
    if source == "ANALYTIC":
        return str(row.origin.get("source", "")).upper() == "ANALYTIC" and not row.origin.get("is_prediction")
    return is_real_run({"run_id":row.run_id}) and is_real_run(row.origin)


def _observation(case, row, encode, source):
    if (row.status != "COMPLETED" or not _eligible_source(row, source)
            or (source == "MEASURED" and (not isinstance(row.run_id,str) or not row.run_id.strip()))):
        return None
    metrics = scoped_metrics(case, row.metrics)
    values = replace(row, metrics=metrics).objective_values(case.objectives)
    residuals = constraint_values(metrics, case)
    if None in values or residuals is None:
        return None
    for i, constraint in enumerate(case.constraints):
        recorded = row.violations.get(constraint.id, 0.)
        if recorded > 0:
            residuals[i] = max(residuals[i], recorded)
    if not row.feasible and not any(r > 0 for r in residuals):
        return None  # An external gate failed without a modelable numerical margin.
    y = [(-v if obj.direction == "maximize" else v) for v, obj in zip(values, case.objectives)]
    return _Observation(np.asarray(encode(row.params)), np.asarray(y), np.asarray(residuals))


def _merit(observation, weight, ideal, span):
    delta = np.abs((observation.y - ideal) / span)
    return observation.violation, float(np.max(np.maximum(weight, 1.e-6) * delta))


def _scale(rows):
    values = np.asarray([row.y for row in rows])
    span = np.ptp(values, axis=0)
    return values.min(axis=0), np.where(span > 1.e-12, span, 1.)


class _Decomposition:
    """Online MOEA/D with Tchebycheff subproblems and feasibility-first replacement."""

    def __init__(self, rng, population, objectives, kinds, promoted):
        self.rng = rng
        self.kinds = kinds
        self.promoted = promoted
        if objectives == 2:
            w = np.linspace(0, 1, population)
            self.weights = np.column_stack((w, 1 - w))
        else:
            self.weights = rng.dirichlet(np.ones(objectives), size=population)
            if population >= objectives:
                self.weights[:objectives] = np.eye(objectives)
        d = np.linalg.norm(self.weights[:, None] - self.weights[None, :], axis=-1)
        self.neighbours = np.argsort(d, axis=1)[:, :min(population, max(2, math.ceil(population / 4)))]
        self.members = []
        self.turn = 0

    def propose(self, rows):
        if not self.members:
            ideal, span = _scale(rows)
            self.members = [min(rows, key=lambda r: _merit(r, w, ideal, span)) for w in self.weights]
            # Warm-start some subproblems with the distinct promoted designs.
            # Restore ordinary feasibility-first competition on the next update.
            available = list(range(len(self.weights)))
            for row in self.promoted[:max(1, len(self.weights)//2)]:
                j = min(available, key=lambda j: _merit(row, self.weights[j], ideal, span))
                self.members[j] = row
                available.remove(j)
        neighbours = self.neighbours[self.turn % len(self.weights)]
        p, q = self.rng.choice(neighbours, size=2, replace=False)
        a, b = self.members[p].x, self.members[q].x
        blend = self.rng.uniform(-0.2, 1.2, len(a))
        child = a * blend + b * (1 - blend)
        mutate = self.rng.random(len(a)) < 1 / len(a)
        mutate[self.rng.integers(len(a))] = True
        for i, kind in enumerate(self.kinds):
            if kind == "choice":
                child[i] = self.rng.random() if mutate[i] else self.rng.choice([a[i], b[i]])
            elif mutate[i]:
                child[i] += self.rng.normal(0, .15)
        return np.clip(child, 0, 1)

    def tell(self, row, rows):
        if self.members and row is not None:
            ideal, span = _scale(rows)
            for j in self.neighbours[self.turn % len(self.weights)]:
                w = self.weights[j]
                if _merit(row, w, ideal, span) < _merit(self.members[j], w, ideal, span):
                    self.members[j] = row
        self.turn += 1


@dataclass
class _Region:
    center: _Observation
    weight: np.ndarray
    radius: float = .25
    successes: int = 0
    failures: int = 0

    def bounds(self):
        return np.stack((np.maximum(0, self.center.x-self.radius), np.minimum(1, self.center.x+self.radius)), axis=1)

    def update(self, batch, rows):
        ideal, span = _scale(rows)
        best = min([self.center, *batch], key=lambda row: _merit(row, self.weight, ideal, span))
        if best is not self.center:
            self.center, self.failures = best, 0
            self.successes += 1
            if self.successes == 2:
                self.radius, self.successes = min(.5, 2*self.radius), 0
        else:
            self.successes = 0
            self.failures += 1
            if self.failures == 2:
                self.radius, self.failures = max(.05, self.radius/2), 0


def _regions(rows, promoted):
    ideal, span = _scale(rows)
    objectives = len(ideal)
    w = np.ones(objectives)/objectives
    first = promoted[0] if promoted else min(rows, key=lambda row: _merit(row, w, ideal, span))
    second = max(promoted if len(promoted)>1 else rows, key=lambda row: np.linalg.norm(row.x - first.x))
    weight = w.copy()
    weight[-1] += 1
    return [_Region(first, w), _Region(second, weight/weight.sum())]


def _json_numbers(value):
    """Unavailable holdout scores are represented by null in strict JSON artifacts."""
    if isinstance(value, dict):
        return {k: _json_numbers(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, np.ndarray)):
        return [_json_numbers(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    return None if isinstance(value, float) and not math.isfinite(value) else value


def run_portfolio(case, executor, *, method, budget, pop_size=8, generations=4, seed=0,
                  initial_entries=(), initial_params=(), space=None, prepare=None, options=None,
                  observation_source="MEASURED"):
    """Run fine search; a generation permits at most pop_size new solver calls.

    Screening records must come from the same case, geometry and evaluation
    protocol. Reference points in options use the case's objective units/directions.
    """
    validate_portfolio(case, method, options)
    if observation_source not in {"MEASURED","ANALYTIC"}:
        raise ValueError("observation_source must be MEASURED or ANALYTIC")
    if type(budget) is not int or budget < 0 or type(pop_size) is not int or pop_size < 2 or type(generations) is not int or generations < 1:
        raise ValueError("invalid search budget, population or generation count")
    options = options or {}
    rng = np.random.default_rng(seed)
    base = case.family.param_space
    encode = base.to_vector if space is None else space.to_unit
    decode = base.from_vector if space is None else space.sample
    canonical = base.validate if space is None else space.canonical
    def candidate(params):
        clean = canonical(params)
        if prepare is not None:
            prepared = prepare(clean)
            if prepared is None:
                raise ValueError("rejected by design validator")
            clean = canonical(prepared)
        return case.make_candidate(clean)

    rows = []
    screened = {}
    occupied = set()
    reused_ids = []
    for record in initial_entries:
        if isinstance(record, Evaluation):
            e = record
        else:
            if ((observation_source == "MEASURED" and not is_real_run(record)) or
                    (observation_source == "ANALYTIC" and record.get("source") != "ANALYTIC")):
                continue
            e = Evaluation(candidate_id=record.get("candidate_id"), family_id=record.get("family_id", case.family.family_id),
                           params=record.get("params", {}), metrics=record.get("metrics", {}),
                           feasible=record.get("feasible") is True, violations=record.get("violations") or {},
                           run_id=record.get("run_id"), status=record.get("status"), origin=record.get("origin") or {})
        if e.family_id != case.family.family_id:
            continue
        try:
            c = candidate(e.params)
        except ValueError:
            continue
        if c.candidate_id != e.candidate_id or c.candidate_id in occupied:
            continue
        row = _observation(case, e, encode, observation_source)
        if row is not None:
            rows.append(row)
            screened[c.candidate_id] = row
            if e.run_id:
                reused_ids.append(e.run_id)
            occupied.add(c.candidate_id)
        elif _eligible_source(e, observation_source) and e.status in {"FAILED", "MODEL_FAILED", "TIMEOUT", "STALLED", "COMPLETED", "INELIGIBLE"}:
            occupied.add(c.candidate_id)
    reused = len(rows)
    promoted, unevaluated_seeds = [], []
    for params in initial_params:
        try:
            c = candidate(params)
        except ValueError:
            continue
        if c.candidate_id in screened:
            promoted.append(screened[c.candidate_id])
        else:
            unevaluated_seeds.append(c.params)
    seeds = iter(unevaluated_seeds)
    entries, history = [], []
    kinds = [p.kind for p in base]
    selected = method
    reason = "explicit"
    if method == "auto":
        if _use_evolution(case, options):
            selected, reason = "moead", "single objective, discrete structure or inexpensive evaluations"
        else:
            reason = "expensive evaluations; acquisition backend checks held-out model quality"
    if selected == "moead":
        evolution = _Decomposition(rng, pop_size, len(case.objectives), kinds, promoted)
    regions = []
    empty_batches = 0
    limit = min(budget, pop_size*generations)
    box = np.array([(0., 1.)]*len(base))
    while len(entries) < limit:
        count = min(options.get("batch_size", 2), pop_size, limit-len(entries))
        proposals = []
        bounds, training, region = box, rows, None
        info = {"requested": method, "policy": selected, "reason": reason, "observations": len(rows)}
        name = "initial_sampling"
        if selected == "moead" and rows and len(occupied) >= pop_size:
            count = 1  # update neighbouring subproblems immediately after evaluation
            proposals = [evolution.propose(rows)]
            name = "moead"
        elif selected in BO_METHODS | {"auto"} and len(rows) >= (max(4,min(10,len(base)+1)) if selected == "auto" else 2):
            acquisition = selected
            if selected == "multi_trust_region":
                if not regions:
                    regions = _regions(rows, promoted)
                index = len(history) % len(regions)
                region = regions[index]
                bounds = region.bounds()
                training = [r for r in rows if np.all((r.x >= bounds[:,0]) & (r.x <= bounds[:,1]))]
                info.update(region=index, radius=region.radius, local_observations=len(training))
                acquisition = "qlognehvi"
                name = "local_sampling"
            if len(training) >= 2:
                ref = options.get("reference_point")
                if ref is not None:
                    ref = [-v if o.direction == "maximize" else v for o,v in zip(case.objectives,ref)]
                batch = backends.select_batch(
                    [r.x for r in training], [r.y for r in training], bounds, count=count,
                    method=acquisition, seed=int(rng.integers(2**31)), constraint_obs=[r.g for r in training],
                    weights=options.get("weights"), reference_point=ref)
                name = batch.method
                proposals = list(batch.points)
                info.update(diagnostics=_json_numbers(batch.diagnostics), note=batch.note)
        new_rows, attempts, proposed_calls = [], 0, 0
        duplicate = invalid = 0
        for attempt in range(64*count + len(proposals)):
            from_model = attempt < len(proposals)
            try:
                if from_model:
                    c = candidate(decode(proposals[attempt]))
                else:
                    start = next(seeds, None) if name == "initial_sampling" else None
                    raw = start if start is not None else decode(rng.uniform(bounds[:,0],bounds[:,1]))
                    c = candidate(raw)
                x = np.asarray(encode(c.params))
                if c.candidate_id in occupied:
                    duplicate += 1
                    continue
                if region and np.any((x < bounds[:,0]) | (x > bounds[:,1])):
                    invalid += 1
                    continue
            except ValueError:
                invalid += 1
                continue
            occupied.add(c.candidate_id)
            source = name
            if not from_model:
                source = "local_sampling" if region else "initial_sampling" if not proposals else "recovery_sampling"
            proposal = {"search_proposal":source, "search_policy":selected}
            entry = executor.evaluate(replace(c,origin={**c.origin, **proposal}))
            if entry.candidate_id != c.candidate_id or entry.family_id != c.family_id or entry.params != c.params:
                raise ValueError("executor result does not identify the submitted candidate")
            row = _observation(case, entry, encode, observation_source)
            if row is not None:
                rows.append(row)
                new_rows.append(row)
            origin = dict(entry.origin)
            origin.update(proposal)
            status = entry.status
            if status == "COMPLETED" and not _eligible_source(entry, observation_source):
                status = "INELIGIBLE"
                origin["search_exclusion"] = "evaluation source does not match the search protocol"
            entries.append(replace(entry, status=status, origin=origin,
                                   feasible=bool(row is not None and row.violation == 0)))
            attempts += 1
            proposed_calls += int(from_model)
            if selected == "moead":
                evolution.tell(row, rows)
            if attempts == count:
                break
        if region is not None:
            region.update(new_rows, rows)
            info["next_radius"] = region.radius
        history.append(dict(info, method=name, solver_calls=attempts, proposal_calls=proposed_calls,
                            sampling_calls=attempts-proposed_calls, duplicates_skipped=duplicate,
                            invalid_proposals=invalid))
        empty_batches = empty_batches + 1 if not attempts else 0
        if empty_batches >= (len(regions) if region is not None else 1):
            break  # every active region got a chance to propose a new design
    counts = dict(Counter(e.origin["search_proposal"] for e in entries))
    termination = ("call_budget" if len(entries) == budget else
                   "generation_limit" if len(entries) == limit else "no_new_valid_candidate")
    return {"case": case.case_id, "observation_source": observation_source, "entries": entries, "evaluations": len(entries),
            "feasible": sum(e.feasible for e in entries), "budget_exhausted": len(entries) == budget,
            "requested_method": method, "actual_methods": list(counts), "method_counts": counts,
            "termination_reason": termination, "history": history,
            "reused_screening": reused, "screening_run_ids": reused_ids,
            "screening_candidate_ids": list(screened), "result_x": None}
