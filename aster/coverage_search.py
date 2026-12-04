"""Screening by physical feature coverage and measured, per-stratum Pareto elites."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import math

import numpy as np

from .learning_contract import stored_contract
from .design_history import is_real_run
from .optimize import fast_non_dominated_sort, requirement_value
from .pareto import archive_from_runs
from .search_space import CandidateRejected


def _key(point):
    return json.dumps(point, allow_nan=False, sort_keys=True)


def _pool_limit(count, pool_size):
    if type(count) is not int or count < 1:
        raise ValueError("screening count must be a positive integer")
    if pool_size is None:
        return max(count, min(4096, max(64, 12 * count)))
    if type(pool_size) is not int or pool_size < count:
        raise ValueError("pool_size must be an integer at least as large as the batch")
    return pool_size


def _pool(space, vectors, occupied):
    seen = {_key(p) for p in occupied}
    points, reasons = [], Counter()
    duplicates = attempted = rejected = 0
    for vector in vectors:
        attempted += 1
        try:
            point = space.sample(vector)
        except CandidateRejected as exc:
            rejected += 1
            reasons.update(exc.reasons)
            continue
        key = _key(point)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        points.append(point)
    return points, {"attempted": attempted, "pool_unique": len(points), "duplicates": duplicates,
                    "rejected": rejected, "rejection_reasons": dict(reasons)}


def _vectors(space, rng, limit):
    """Include axis boundaries before filling the remaining candidate pool."""
    dimension = len(space.param_space)
    centre = np.full(dimension, .5)
    try:
        centre = np.asarray(space.to_unit(space.param_space.default()), dtype=float)
    except ValueError:
        pass  # A new geometry constraint can exclude the inherited default.
    yield centre
    generated = 1
    for axis in range(dimension):
        for edge in (0., 1.):
            if generated >= limit:
                return
            v = centre.copy()
            v[axis] = edge
            yield v
            generated += 1
    for _ in range(generated, limit):
        yield rng.random(dimension)


def _spread(space, pool, count, prior, scores=None):
    """Balance cell visits; break ties by maximin distance or predicted utility."""
    reference = [space.features(p) for p in prior]
    descriptors = [space.features(p) for p in pool]
    visits = Counter(map(space.feature_stratum, reference))
    cells = [space.feature_stratum(f) for f in descriptors]
    nearest = [min((space.feature_distance(f, ref) for ref in reference), default=1.)
               for f in descriptors]
    remaining = list(range(len(pool)))
    selected = []
    for step in range(min(count, len(pool))):
        # Reserve alternating decisions for exploration even if the model is confident.
        if scores is not None and step % 2 == 0:
            priority = lambda i: (-visits[cells[i]], scores[i], nearest[i])
        else:
            priority = lambda i: (-visits[cells[i]], nearest[i])
        winner = max(remaining, key=priority)
        remaining.remove(winner)
        point = pool[winner]
        selected.append(point)
        visits[cells[winner]] += 1
        for i in remaining:
            nearest[i] = min(nearest[i], space.feature_distance(descriptors[i], descriptors[winner]))
    return selected


def plan_screen(space, count, seed=0, *, anchors=(), pool_size=None):
    """Reserve declared anchors and explicit paired controls before space-filling."""
    limit = _pool_limit(count, pool_size)
    required = {}
    for point in [*space.anchors, *anchors]:
        clean = space.canonical(point)
        required[_key(clean)] = clean
    selected = list(required.values())
    if len(selected) > count:
        raise ValueError("screening batch cannot accommodate all unique anchors")
    pool, report = _pool(space, _vectors(space, np.random.default_rng(seed), limit), selected)
    selected.extend(_spread(space, pool, count - len(selected), selected))
    _, coverage = space.audit(selected)
    return selected, {**report, "method": "stratified_maximin", "anchors": len(required),
                      "requested": count, "selected": len(selected), "coverage": coverage}


def _history(case, space, rows):
    """Only completed measured rows may become parents. All attempts suppress resubmission."""
    occupied, sources = {}, []
    for row in rows:
        if (row.get("status") in {"PLANNED", "PROPOSED", "PREDICTED", "UNMEASURED", "BUDGET_EXHAUSTED"}
                or not is_real_run(row) or not is_real_run(row.get("origin") or {})):
            continue
        contract = stored_contract(row)
        case_id = row.get("case") or row.get("case_name") or contract.get("case_id")
        family = row.get("family_id") or contract.get("family_id")
        if (case_id and case_id != case.case_id) or (family and family != case.family.family_id):
            continue
        try:
            clean = space.canonical(row["params"])
        except (KeyError, TypeError, ValueError):
            continue
        occupied[_key(clean)] = clean
        if row.get("params") == clean and row.get("status") == "COMPLETED" and row.get("run_id"):
            sources.append({**row, "case": case.case_id, "params": clean})
    measured = {}
    for entry in archive_from_runs(case, sources).entries.values():
        if all(requirement_value(entry.metrics, req) is not None for req in [*case.constraints, *case.objectives]):
            if entry.feasible or entry.total_violation > 0:
                measured[_key(entry.params)] = entry
    return list(occupied.values()), list(measured.values())


def _cell_fronts(case, space, measured):
    grouped = defaultdict(list)
    for entry in measured:
        grouped[space.stratum(entry.params)].append(entry)
    elites = {}
    for cell, entries in grouped.items():
        fronts = fast_non_dominated_sort(entries, case.objectives)
        if fronts:
            elites[cell] = fronts[0]
        else:
            smallest = min(e.total_violation for e in entries)
            elites[cell] = [e for e in entries if e.total_violation == smallest]
    return elites


def _offspring(space, cells, rng, limit):
    dimension = len(space.param_space)
    parents = [[np.asarray(space.to_unit(e.params)) for e in entries] for entries in cells.values()]
    def parent():
        cell = parents[int(rng.integers(len(parents)))]
        return cell[int(rng.integers(len(cell)))]
    for i in range(limit):
        if not parents or i % 4 == 3:
            yield rng.random(dimension)
            continue
        child = np.where(rng.random(dimension) < .5, parent(), parent())
        mutate = rng.random(dimension) < 1./dimension
        mutate[int(rng.integers(dimension))] = True
        values = child[mutate] + rng.normal(0., .15, size=mutate.sum())
        child[mutate] = np.clip(values, 0., 1.)
        yield child


def _encode(space, params):
    """Physical coordinates for interpolation; categorical distances are unordered."""
    vector = []
    for spec in space.param_space:
        if spec.kind == "choice":
            vector.extend(float(params[spec.name] == choice) / math.sqrt(2) for choice in spec.choices)
        else:
            vector.append(spec.normalize(params[spec.name]))
    return vector


def _predict(train_x, train_y, targets, *, leave_one_out=False):
    """Local inverse-distance interpolation; keep memory linear in the training size."""
    result = []
    k = min(5, len(train_x)-int(leave_one_out))
    for index, target in enumerate(targets):
        squared = np.sum((train_x-target)**2, axis=1)
        if leave_one_out:
            squared[index] = np.inf
        near = np.argpartition(squared, k-1)[:k]
        weights = 1./np.maximum(1.e-12, squared[near])
        result.append(np.average(train_y[near], axis=0, weights=weights))
    return np.asarray(result)


def _surrogate_scores(case, space, measured, pool, rng):
    """Model measured objectives and violation. Require a leave-one-out gain over the mean."""
    report = {"model": "inverse_distance_neighbors", "training_points": len(measured)}
    if len(measured) < 5 or not pool:
        return None, {**report, "status": "insufficient_data" if len(measured) < 5 else "empty_pool"}
    train_x = np.array([_encode(space, e.params) for e in measured])
    signs = [1 if obj.direction == "maximize" else -1 for obj in case.objectives]
    objective = np.asarray([e.objective_values(case.objectives) for e in measured]) * signs
    violation = np.array([e.total_violation for e in measured])
    values = np.column_stack((objective, violation))
    span = np.ptp(values, axis=0)
    if not np.any(span):
        return None, {**report, "status": "constant_targets"}
    normalized = (values-values.min(axis=0))/np.where(span > 0, span, 1.)
    loo = _predict(train_x, normalized, train_x, leave_one_out=True)
    baseline = (normalized.sum(axis=0)-normalized)/(len(measured)-1)
    loss = np.mean((loo-normalized)**2, axis=0)
    reference = np.mean((baseline-normalized)**2, axis=0)
    useful = span > 0
    report["loo_mse"] = loss.tolist()
    report["mean_baseline_loo_mse"] = reference.tolist()
    if np.any(loss[useful] > reference[useful]) or not np.any(loss[useful] < reference[useful]):
        return None, {**report, "status": "holdout_failed"}
    predictions = _predict(train_x, normalized, [_encode(space,p) for p in pool])
    weights = rng.dirichlet(np.ones(len(case.objectives)))
    # Only measured feasibility controls archive membership. Predictions order new trials.
    score = -np.max(weights*(1-predictions[:,:-1]), axis=1)
    if span[-1] > 0:
        score -= predictions[:,-1]
    return score, {**report, "status": "used", "objective_weights": weights.tolist()}


def propose_next(case, space, rows, count, seed=0, *, method="mome", pool_size=None):
    """Propose unevaluated offspring from the per-cell archive and fresh immigrants."""
    if method not in ("mome", "surrogate_qd"):
        raise ValueError("adaptive screening must use mome or surrogate_qd")
    limit = _pool_limit(count, pool_size)
    rng = np.random.default_rng(seed)
    occupied, measured = _history(case, space, rows)
    cells = _cell_fronts(case, space, measured)
    pool, report = _pool(space, _offspring(space, cells, rng, limit), occupied)
    scores = None
    if method == "surrogate_qd":
        scores, report["surrogate"] = _surrogate_scores(case, space, measured, pool, rng)
    selected = _spread(space, pool, count, occupied, scores)
    _, coverage = space.audit(selected)
    return selected, {**report, "method": method, "requested": count, "selected": len(selected),
                      "previous_unique_attempts": len(occupied), "measured_parents": len(measured),
                      "elite_archive": [{"stratum": list(cell), "run_ids": [e.run_id for e in entries]}
                                        for cell, entries in cells.items()], "coverage": coverage}


def _crowding(front, objectives):
    """Within a Pareto layer, give isolated objective trade-offs priority."""
    score = {e.candidate_id: 0. for e in front}
    for obj in objectives:
        ordered = sorted(front, key=lambda e: requirement_value(e.metrics, obj))
        values = [requirement_value(e.metrics, obj) for e in ordered]
        span = values[-1]-values[0]
        if span <= 0:
            continue
        score[ordered[0].candidate_id] = score[ordered[-1].candidate_id] = math.inf
        for i, entry in enumerate(ordered[1:-1], 1):
            score[entry.candidate_id] += (values[i+1]-values[i-1])/span
    return sorted(front, key=lambda e: (-score[e.candidate_id], e.candidate_id))


def promote(case, space, rows, count):
    """Promote on measured quality, reserving a minority of seats for other cells."""
    if type(count) is not int or count < 0:
        raise ValueError("promotion count must be a nonnegative integer")
    _, measured = _history(case, space, rows)
    fronts = fast_non_dominated_sort(measured, case.objectives)
    ordered = [e for front in fronts for e in _crowding(front,case.objectives)]
    ordered.extend(sorted((e for e in measured if not e.feasible),
                          key=lambda e: (e.total_violation, e.candidate_id)))
    seats = min(count,len(ordered))
    reserved = max(1,seats//3) if seats >= 2 else 0
    selected = ordered[:seats-reserved]
    represented = {space.stratum(e.params) for e in selected}
    visits = Counter(space.stratum(e.params) for e in measured)
    extras = []
    for _ in range(reserved):
        other = [e for e in ordered if space.stratum(e.params) not in represented]
        if not other:
            break
        winner = min(other, key=lambda e: (not e.feasible, e.total_violation,
                                           visits[space.stratum(e.params)]))
        selected.append(winner)
        represented.add(space.stratum(winner.params))
        extras.append(winner.run_id)
    selected_ids = {e.run_id for e in selected}
    selected.extend([e for e in ordered if e.run_id not in selected_ids][:seats-len(selected)])
    return [e.params for e in selected], {"measured_unique": len(measured),
                "promoted_runs": [e.run_id for e in selected], "coverage_seats": extras}
