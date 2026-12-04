"""Pre-solve screening shared by the CLI and guarded workflow."""
from __future__ import annotations

from collections import Counter
from itertools import islice
import json
import math

import numpy as np

from .doe import plan_doe
from .search_space import CandidateRejected, SearchSpace

ADAPTIVE_SCREENERS = {"mome", "surrogate_qd"}
COVERAGE_SCREENERS = {"stratified_maximin", *ADAPTIVE_SCREENERS}


def compile_space(case, plan, model=None):
    def check(params):
        failures = []
        for group, validate in (("geometry", model.validate_geometry), ("em", model.validate_em_setup)):
            outcome = validate(params)
            if not outcome.valid:
                checks = [key for key, ok in outcome.checks.items() if not ok]
                failures.extend(f"{group}:{key}" for key in checks or ["invalid"])
        if failures:
            raise CandidateRejected(*failures)

    return SearchSpace(case.family.param_space, plan.design_space, validator=check if model else None)


def validate_screen_options(plan):
    options = plan.screening_options
    if not isinstance(options, dict) or set(options) - {"batch_size", "pool_size", "promotion_count"}:
        raise ValueError("unknown screening_options key")
    for key, value in options.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"screening_options.{key} must be a positive integer")
    strategy = plan.strategy["screening"]
    if "batch_size" in options and strategy not in ADAPTIVE_SCREENERS:
        raise ValueError("screening batch_size requires an adaptive screening strategy")
    if "pool_size" in options and strategy not in COVERAGE_SCREENERS:
        raise ValueError("pool_size requires a coverage screening strategy")


def _latin_vectors(dimensions, batch_size, seed):
    """Randomly pair one unit-coordinate sample from each stratum of each axis."""
    rng = np.random.default_rng(int(seed) % (1 << 64))
    while True:
        batch = [(rng.permutation(batch_size) + rng.random(batch_size))/batch_size
                 for _ in range(dimensions)]
        yield from zip(*batch)


def _declared_doe(case, plan, space, count, seed):
    """Preserve anchors and refill rejected designs within a bounded proposal pool."""
    method = plan.strategy["screening"]
    selected = list(space.anchors)
    required = len(selected)
    if required > count:
        raise ValueError(f"screening budget {count} cannot accommodate {required} unique design anchors")
    slots = count-required
    limit = max(64, 8*slots) if slots else 0
    key = lambda p: json.dumps(p, sort_keys=True, allow_nan=False)
    seen = {key(p) for p in selected}
    reasons = Counter()
    attempted = rejected = duplicates = 0
    exhausted = "proposal_limit"
    if slots and method == "grid":
        # First visit a spaced subset of the static lattice. Interleave the
        # remaining lattice points when a slot needs refilling after validation.
        grid = grid_points(case, plan, max_candidates=limit+1)
        if len(grid) <= limit:
            exhausted = "grid_exhausted"
        else:
            del grid[len(grid)//2]  # Preserve both lattice endpoints.
        indices = list(np.linspace(0, len(grid)-1, min(slots, len(grid)), dtype=int))
        rest = sorted(set(range(len(grid))) - set(indices))
        indices.extend(np.random.default_rng(0).permutation(rest))
        proposals = (grid[i] for i in indices)
        decode = space.canonical
    elif slots:
        proposals = islice(_latin_vectors(len(space.param_space), slots, seed), limit)
        decode = space.sample
    else:
        proposals = ()
        decode = space.canonical
    for proposal in proposals:
        attempted += 1
        try:
            point = decode(proposal)
        except CandidateRejected as exc:
            rejected += 1
            reasons.update(exc.reasons)
            continue
        identity = key(point)
        if identity in seen:
            duplicates += 1
            continue
        selected.append(point)
        seen.add(identity)
        if len(selected) == count:
            break
    return selected, {"method": method, "requested": count, "selected": len(selected),
                      "anchors": required, "attempted": attempted, "duplicates": duplicates,
                      "rejected": rejected, "rejection_reasons": dict(sorted(reasons.items())),
                      "unfilled_budget": count-len(selected), "proposal_limit": limit,
                      "stop_reason": "budget_filled" if len(selected) == count else exhausted}


def preview_screening(case, plan, space, *, candidates=None, seed=0):
    """Plan the first batch without starting a campaign or invoking a solver."""
    strategy = plan.strategy["screening"]
    count = plan.budget.get("screening_candidates", 8)
    if count < 1:
        raise ValueError("screening disabled by zero candidate budget")
    diagnostics = {}
    if candidates is not None:
        points = list(islice(candidates, count + 1))
        if len(points) > count:
            raise ValueError("explicit candidates exceed screening budget")
        if not plan.design_space:
            for point in points:
                if case.family.param_space.validate(dict(point)) != point:
                    raise ValueError("explicit candidate contains a non-canonical parameter")
    elif strategy in COVERAGE_SCREENERS:
        from .coverage_search import plan_screen
        initial = count
        if strategy in ADAPTIVE_SCREENERS:
            initial = min(count, max(len(space.anchors), screening_batch_size(plan)))
        points, diagnostics = plan_screen(space, initial, seed, pool_size=plan.screening_options.get("pool_size"))
    elif plan.design_space and strategy in {"grid", "lhs"}:
        points, diagnostics = _declared_doe(case, plan, space, count, seed)
    elif strategy == "grid":
        points = grid_points(case, plan, max_candidates=count)
    else:
        planned = plan_doe(case.family.param_space, case.case_id, count=count, seed=seed)
        points = planned.points
    selected, audit = space.audit(points)
    if candidates is not None and audit["rejected"]:
        raise ValueError(f"explicit candidates failed preflight: {audit['rejection_reasons']}")
    return {"strategy": strategy, "seed": seed, "budget": count, "selected": selected,
            "coverage": audit, "selection": diagnostics, "solver_calls": 0}


def screening_batch_size(plan):
    count = plan.budget.get("screening_candidates", 8)
    return plan.screening_options.get("batch_size", max(1, (count + 2) // 3))


def grid_points(case, plan, *, max_candidates: int = 64) -> list[dict[str, Any]]:
    """Small deterministic lattice from plan.parameter_space or case bounds."""
    params = list(case.family.param_space)
    sizes, steps = [], []
    for param in params:
        if param.kind == "choice":
            sizes.append(len(param.choices))
            steps.append(None)
            continue
        step = plan.parameter_space.get(param.name, {}).get("step")
        if step is None:
            step = 1 if param.kind == "int" else (param.integer_step or (param.high - param.low) / 2)
        sizes.append(1 + math.floor((param.high - param.low) / step + 1e-10))
        steps.append(step)
    # A short prefix of a Cartesian product leaves the leading dimensions
    # fixed. Address spaced lattice indices directly without constructing
    # all combinations (and retain the ordinary grid order when it fits).
    total = math.prod(sizes)
    take = min(total, max_candidates)
    axes = list(zip(params, sizes, steps))
    points = []
    for i in range(take):
        index = i * (total - 1) // max(1, take - 1)
        point = {}
        for param, size, step in reversed(axes):
            index, offset = divmod(index, size)
            value = (param.choices[offset] if step is None else
                     min(param.high, round(param.low + offset * step, 12)))
            point[param.name] = param.validate(value)
        points.append(point)
    return points

\r\n