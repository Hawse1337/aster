"""Measured constraint shortfalls and mixed local/global proposals before first feasibility."""
from __future__ import annotations

import random

from .core import latin_hypercube
from .learning_contract import finite_metrics
from .optimize import constraint_violation
from .risk import failure_kind


def _constraint_detail(c, metrics, run):
    derived = c.kind.endswith("_margin_db")
    value = metrics.get(c.id, metrics.get(c.kind))
    guard_metrics = run.get("_recorded_constraint_metrics", run.get("metrics")) or {}
    observed = guard_metrics.get(c.id)
    # Distinct per-band constraints may have the same metric kind. Conversely,
    # derived margins must always come from this profile's raw-response assessment.
    if not derived and c.id in guard_metrics:
        value = observed.get("value") if isinstance(observed, dict) else observed
    value = None if isinstance(value, bool) else finite_metrics({c.id: value})[c.id]
    delta = None if value is None else constraint_violation(value, c)
    state = "unknown" if delta is None else "violated" if delta > 0 else "satisfied"
    if not derived and delta == 0:
        verdicts = (run.get("metric_checks"), run.get("constraint_pass"))
        rejected = any(isinstance(v, dict) and any(v.get(k) in (False, 0) for k in (c.id, c.kind))
                       for v in verdicts)
        recorded = finite_metrics(run.get("violations") or {})
        if (rejected or isinstance(observed, dict) and observed.get("passed") in (False, 0)
                or any((recorded.get(k) or 0.) > 0 for k in (c.id, c.kind))):
            state, delta = "unquantified_failure", None
    return {"id": c.id, "kind": c.kind, "operator": c.operator, "target": c.target,
            "value": value, "unit": getattr(c, "unit", "dB" if derived else ""),
            "violation_scale": c.violation_scale, "state": state,
            "shortfall": None if delta is None else delta * c.violation_scale,
            "normalized_violation": delta}


def feasibility_progress(reports, constraints, compatible):
    """Assess completed, compatible DesignStudy reports using each constraint's physical scale."""
    raw = {r["run_id"]: r for r in compatible}
    rows = {}
    for report in reports:
        rid = report["run_id"]
        run = raw[rid]
        details = [_constraint_detail(c, report["metrics"], run) for c in constraints]
        base_explained = report["base_pass"] or any(
            not d["kind"].endswith("_margin_db") and d["state"] == "violated" for d in details)
        known = (report["complete"] and base_explained
                 and all(d["normalized_violation"] is not None for d in details))
        total = sum(d["normalized_violation"] for d in details) if known else None
        if report["sampled_pass"] and total == 0:
            state = "feasible"
        elif not report["sampled_pass"] and total is not None and total > 0:
            state = "infeasible"
        else:
            # Complete scalar metrics can still hide an independent failing guard verdict.
            state, total = "unknown", None
        rows[rid] = {"state": state, "total_violation": total, "constraints": details}

    repair_ids = sorted((rid for rid in rows if rows[rid]["state"] == "infeasible"),
                        key=lambda rid: (rows[rid]["total_violation"], rid))
    failed = [{"run_id": r["run_id"], "status": r.get("status"), "failure_kind": failure_kind(r)}
              for r in compatible if r.get("status") in
              {"FAILED", "MODEL_FAILED", "TIMEOUT", "STALLED", "BUDGET_EXCEEDED", "RECOVERY_REQUIRED"}]
    return {"rows": rows, "repair_run_ids": repair_ids,
            "closest_run_id": repair_ids[0] if repair_ids else None,
            "failed_attempts": failed}


def feasibility_candidates(space, reports, progress, *, count, seed, validator, anchor_run_id=None):
    """Offer bounded perturbations of measured near-feasible designs and space-filling probes."""
    if count < 1 or not progress["repair_run_ids"]:
        return []
    specs = list(space)
    history = {r["run_id"]: r["params"] for r in reports}
    ids = list(progress["repair_run_ids"])
    if anchor_run_id in ids:
        ids.remove(anchor_run_id)
        ids.insert(0, anchor_run_id)
    observed = {tuple(space.to_vector(params)) for params in history.values()}
    used = set(observed)
    rng = random.Random(seed)

    def distance(a, b):
        return sum((float(x != y) if p.kind == "choice" else (x-y)**2)
                   for x, y, p in zip(a, b, specs))

    def admit(params):
        key = tuple(space.to_vector(params))
        if key in used:
            return False
        try:
            valid = validator(params)
        except (KeyError, TypeError, ValueError):
            return False
        if valid:
            used.add(key)
        return bool(valid)

    # A quarter of a batch goes to global exploration. Serial campaigns still
    # explore periodically; repeated runs of the same geometry do not advance the cycle.
    explore_count = max(1, count // 4) if count > 1 else int(len(observed) % 4 == 0)
    local = []
    def offer_local(params, rid):
        if admit(params):
            local.append({"params": params, "role": "repair", "anchor_run_id": rid,
                          "reason": "local perturbation of a measured constraint violation"})

    for rid in ids:
        if len(local) >= count:
            break
        anchor = history[rid]
        vector = space.to_vector(anchor)
        score = progress["rows"][rid]["total_violation"]
        worse = [space.to_vector(history[j]) for j in ids
                 if progress["rows"][j]["total_violation"] > score]
        # Try one bounded step along the direction of a previously observed
        # decrease in total violation. Choice parameters have no ordinal distance.
        if worse:
            neighbour = min(worse, key=lambda v: distance(vector, v))
            direction = [0. if p.kind == "choice" else x-y for p, x, y in zip(specs, vector, neighbour)]
            size = max(abs(d) for d in direction)
            if size:
                offer_local(space.from_vector([x + .1*d/size for x, d in zip(vector, direction)]), rid)
        coordinates = list(range(len(specs)))
        rng.shuffle(coordinates)
        for index in coordinates:
            p = specs[index]
            if p.kind == "choice":
                values = [v for v in p.choices if v != anchor[p.name]]
            else:
                step = getattr(p, "plan_step", None) or (1. if p.kind == "int" else p.integer_step)
                radius = max(.1, step / (p.high-p.low))
                values = [p.denormalize(vector[index]+s*radius) for s in (-1, 1)]
            rng.shuffle(values)
            for value in values:
                offer_local({**anchor, p.name: value}, rid)
            if len(local) >= count:
                break

    global_needed = max(explore_count, count-len(local))
    local_count = min(len(local), count-global_needed)
    anchors = observed | {tuple(space.to_vector(r["params"])) for r in local[:local_count]}
    used = set(anchors)
    pool = {}
    if global_needed:
        for params in latin_hypercube(space, max(64, count*8), seed=seed):
            if admit(params):
                pool[tuple(space.to_vector(params))] = params
    # Pick points farthest from measured points and already reserved local choices.
    nearest = {v: min(distance(v, a) for a in anchors) for v in pool}
    global_probes = []
    while nearest and len(global_probes) < global_needed:
        chosen = max(nearest, key=nearest.get)
        del nearest[chosen]
        global_probes.append({"params": pool[chosen], "role": "explore", "anchor_run_id": None,
                              "reason": "space-filling probe far from measured geometries"})
        for v in nearest:
            nearest[v] = min(nearest[v], distance(v, chosen))
    taken = {tuple(space.to_vector(r["params"])) for r in global_probes}
    local = [r for r in local if tuple(space.to_vector(r["params"])) not in taken]
    take_local = min(len(local), count-len(global_probes))
    return local[:min(take_local, 1)] + global_probes + local[1:take_local]
