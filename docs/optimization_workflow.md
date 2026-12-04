# Standard optimisation workflow

`aster.opt_workflow` fixes the *process* around an optimisation study.  The
algorithm remains selectable, but an agent cannot silently skip baseline,
screening evidence or the completion gate.

## Plan contract

A study starts with a machine-readable plan, for example
[`examples/optimization_workflow_plan.json`](../examples/optimization_workflow_plan.json):

```json
{
  "case_id": "lens2g4_10g",
  "route": "structural_search",
  "strategy": {
    "screening": "lhs",
    "optimizer": "nsga2",
    "verification": "full_model"
  },
  "budget": {
    "screening_candidates": 8,
    "optimizer_evaluations": 24,
    "full_model_runs": 4
  },
  "parameter_space": {"H_RIM": {"low": 0.15, "high": 1.56, "step": 0.05}},
  "objectives": [{"kind": "peak_gain", "direction": "maximize"}],
  "constraints": [{"kind": "s11", "operator": "<=", "target": -10.0}]
}
```

`load_plan()` validates the plan against a `CaseSpec`: case id, parameter names,
objective kinds and stage/strategy names must match.

## Search from the command line

Generate a local plan or preview one of the two ready-to-use examples. Both
examples reference registered case parameters. The lens example varies the
dielectric contour and the LWA example varies the period, element count and
height taper.

```powershell
aster search init --case lens2g4_10g --out my-plan.json
aster search preflight --plan examples/search_lens2g4_10g.json --seed 7
aster search preflight --plan examples/search_lwa.json --seed 7 --out coverage.json
```

New CLI plans start with `stratified_maximin` and `auto`. Existing LHS/grid
and NSGA plans retain their configured strategies. Preflight runs geometry and
EM setup checks, returning proposed inputs and their feature coverage with
`solver_calls: 0`. It reports constant features, missing boundaries, occupied
strata, rejected proposals and the applicable rule names. An adaptive screening
preview contains the first batch. Later batches use the campaign's actual
outcomes. Use `--candidates points.json` for a list of complete input dictionaries
or put reusable, partially specified paired controls in `design_space.anchors`.

The guarded stage commands read machine-local `ApprovedBuilderConfig` JSON.
Set `campaign_id`, `campaign_dir`, `builder_id`, `project_path`, `outdir_root`
and one explicit AEDT `port` or `pid`. Optional fields include `design`,
`timeout_s` and `param_map`. Relative filesystem paths in this file resolve
against its directory. Aster uses the guard checkout and Python interpreter
from its machine configuration.

```powershell
aster search baseline --plan my-plan.json --config builder.json --run-id ORIGINAL_RUN_ID --baseline-dir original-campaign
aster search screen --plan my-plan.json --config builder.json --seed 7
aster search refine --plan my-plan.json --config builder.json --seed 7
```

`screen` and `refine` call the approved builder and read the measurements it
exports. A build/save-only result with missing measurements is recorded as such.
For a builder followed by a separate HFSS solve and export, use the
`GuardedSolveExecutor` integration below. Baseline registration records a
reference. The acceptance gate separately verifies its evidence.
If a candidate needs approval, the stage records its remaining queue. After
approval, repeat the same `search screen` or `search refine` command with the
same plan and campaign configuration to continue that stage. The waiting
request does not consume a solver-attempt slot.

### Design space and candidate promotion

In the plan's `design_space`:

- `parameters` can specify `low`, `high`, `active_if` and an `inactive` value.
  Bounds may depend on other parameters. Inactive dimensions take their declared
  value or their registered default. Numeric bounds intersect the case limits.
- `derived` computes physical quantities for checks and coverage. Existing
  builders still receive their registered input parameters.
- `constraints` names pre-solve Boolean rules. Expressions support identifiers,
  literals, arithmetic, comparisons, Boolean logic, and `min`, `max`, `abs`.
  The compiler rejects cyclic dependencies.
- `features` declares numeric ranges with optional bin boundaries, or categories
  with `choices`. Numeric distances are range-scaled. Categories use equality.
  `anchors` reserve baseline, paired and boundary designs in the first batch.

The lens example uses knee radius and the physical height drop to the rim. The
LWA example uses `p_mm * n_units` for aperture length and `a1 + a2` for the net
change in rib height. Each case keeps its own physical constraints.

| Screening strategy | How candidates are selected |
| --- | --- |
| `lhs`, `grid` | Existing Latin hypercube or bounded lattice sampling. |
| `stratified_maximin` | Keeps the declared anchors, then favours underrepresented feature strata and large distances from designs already selected. |
| `mome` | Crosses and mutates representatives from the measured Pareto front in each stratum, with fresh exploratory designs. Cells without a feasible member retain a representative with low normalized constraint violation. |
| `surrogate_qd` | Adds a local inverse-distance model to the same screening loop. A leave-one-out check controls its use. Alternating picks preserve exploration within the batch. |

`screening_options.pool_size` sets the number of attempted proposals per batch.
`batch_size` controls multi-round screening. `promotion_count` sets the number
of measured representatives passed to refinement. Coverage-aware promotion
reserves a minority of seats for additional strata. Failed designs and model
predictions cannot become measured elites.

If the mandatory controls exceed the first-batch budget, planning reports an
error before submission. A constrained or exhausted discrete pool can return a
partial batch. Inspect the proposal and rejection counts before increasing
the pool size. An empty preflight produces a nonzero CLI exit code. When no
measured parent qualifies, the adaptive methods explore freshly sampled
designs. A failed surrogate validation returns selection to feature coverage.

### Refinement methods and evidence

| Optimizer | Intended use |
| --- | --- |
| `nsga2`, `nsga3` | Population search and comparison with existing campaigns. |
| `moead` | Constrained evolutionary search with weighted decomposition and neighbourhood updates. |
| `qlognehvi` | Batch, constrained hypervolume improvement for a small number of competing objectives. |
| `qlognparego` | Batch scalarized search, with optional `search_options.weights` in declared objective order. |
| `multi_trust_region` | Local trust regions for continuous search around several observed designs. |
| `auto` | Selects an eligible method using evaluation cost, parameter types, observations and surrogate diagnostics. Configure `search_options.evaluation_cost` as `cheap` or `expensive`. |

Bayesian acquisition uses the `acquisition` installation extra and records
the actual backend, fallback and model diagnostics in the search archive.
Predicted acquisition scores guide proposals. Performance and feasibility
come from completed guarded evaluations.

The explicit continuous Bayesian methods require Torch and BoTorch, multiple
objectives, and a space without unordered category parameters. For categorical
cases, use `moead` or `auto`. Hard performance limits belong in the case
constraints even when the search uses preference weights.

With matching evaluation protocols the portfolio may use previous screening
observations as training data. Its search archive counts only new evaluations.
For a change of symmetry, mesh, fidelity, metric definition or solve recipe,
set distinct IDs, for example
`"evaluation_protocols": {"screening": "quarter-v1", "search": "half-v1"}`.
The approved-builder workflow also compares the source project digest and the
approved Builder script digest before reusing a measured screening result.
The protocol IDs identify the rest of the solve recipe, including mesh and
external inputs. Custom executor factories require explicit matching IDs for
observation reuse. New performance claims are verified from their own
full-model artifacts.

To exercise a challenger on the analytic benchmark with a shared initial batch
and an equal solver-time budget, run
`aster compare-strategies --demo --challenger qlognehvi --output comparison.json`.
The report records the actual acquisition used. Replay it with
`aster compare-strategies --report comparison.json`. Times in an analytic
benchmark are modelled. The Python paired-comparison API also accepts recorded
solver durations and a common design-space declaration.

## Stage machine

```text
definition -> baseline -> screening -> search -> acceptance -> delivery
```

The runner records each stage and its artifacts in
`<campaign_dir>/optimization_workflow.json`:

| Stage | Required evidence |
|---|---|
| baseline | real baseline run id |
| screening | campaign dir, manifest, gate |
| search | optimizer archive, manifest, gate |
| acceptance | acceptance report |
| delivery | delivery report path |

Screening cannot run before a baseline is recorded. Search cannot run before
screening evidence exists. The final `gate()` reports every missing stage.

## Usage

```python
from aster.approved_builder import ApprovedBuilderConfig
from aster.opt_workflow import WorkflowRunner, load_plan

plan = load_plan(r"examples/optimization_workflow_plan.json", case=case)
# final_profile is the case owner's measured band and/or angular coverage
# specification, with the approved full-model recipe_id from the guard history.
plan.verification_profile = final_profile
config = ApprovedBuilderConfig(
    campaign_id="lens-20261123",
    campaign_dir=r"C:\...\campaign",
    builder_id="p0_model",
    project_path=r"C:\...\base.aedt",
    outdir_root=r"C:\...\runs",
    port=50175,
    design="Trunc_10GHz",
)
runner = WorkflowRunner(case, config, plan)
runner.record_baseline("baseline-run-id", {"campaign_dir": r"C:\...\baseline-campaign"})
screening = runner.run_screening()       # LHS/DoE through the approved builder
search = runner.run_search()             # NSGA-II through the approved builder
runner.record_acceptance({"campaign_dir": r"C:\...\full-model-campaign", "run_id": full_model_run_id})
runner.record_delivery(r"C:\...\report.md")
print(runner.gate())
```

The screening and search paths use `ApprovedBuilderExecutor` and the
`run_approved_builder` guard capability; they never require arbitrary code.

## What this fixes

- the runner relates its own search records to an explicit campaign and plan;
- every stage leaves a file the GUI/operator can inspect;
- screening vs search vs acceptance are distinct;
- an algorithm can be changed explicitly in the plan, not silently improvised.


### Projects that need a real solve

The stock `ApprovedBuilderExecutor` only calls the approved builder (build/save). For a project that
must submit a guarded HFSS solve and export native results, use the optional
`aster.solve_adapter.GuardedSolveExecutor`:

```python
from aster.solve_adapter import GuardedSolveConfig, GuardedSolveExecutor

solve = GuardedSolveConfig(
    guard_dir=r"C:\ProgramData\ansys-aedt-mcp",
    design="Trunc_10GHz",
    fixed_params={"gap_mm": 0.384},
    frequencies_ghz=(5.0, 8.0),
    num_tasks=1,
)
runner = WorkflowRunner(
    case, config, plan,
    executor_factory=lambda c, cfg: GuardedSolveExecutor(c, cfg, solve, bridge=bridge),
)
```

The adapter still goes through `submit_guarded_run`/the guard bridge, waits for a terminal run,
copies `result.s1p` and far-field files, and records the guard campaign/run identity in
`Evaluation.origin`. A project-specific spec/metric mapping can be supplied with
`spec_factory`/`metric_hook`. `run_approved_campaign(..., executor=...)` accepts the same object.
## Evidence registration and native sampling

For a guarded run that was launched by a project adapter, record it with
`workflow_evidence.attach_run(...)` instead of hand-writing `real_runs.jsonl`.
It writes the real-job identity, the pre-solve `case_contract` recipe, builder
SHA and an archive entry; `replay_selected` remains the authority for the
verdict.

`GuardedSolveConfig.run_params` is copied into the guarded submit `params`
(e.g. `symmetry="none"` plus recipe/design metadata). Put geometry-fixed values
in `fixed_params` for the builder and the same identity fields in `run_params`
for the guard run; a project-native check can then verify the full-model
geometry from `run.json`.

True native 5° patterns require the builder's far-field sampling parameter
(`ff_step_deg`) to be approved once and then supplied as a normal builder
parameter. Exported reports cannot turn a 10° solved sphere into true 5° data.
## Current scope

- The offline preflight and examples exercise screening on two different antenna
  families. Measured comparisons use guard-backed runs with a shared budget.
- A project-specific plan can declare `verification_profile` with the exact
  full-model `recipe_id`, optional `builder_sha256`, and `band` and/or `coverage`
  using the band and angular acceptance specifications. A registered project
  `native_check` can implement a discrete-frequency or project-specific pattern
  requirement. Every declared check must pass. A positive verdict
  needs a completed matching geometry, guarded run and worker record. The
  recipe identity must identify the intended physical model. The acceptance
  operation reads an existing full-model campaign and spends no solver budget.
- A negative or incomplete result may be delivered as a diagnostic report.
  `gate()["workflow_complete"]` describes process evidence and `gate()["passed"]`
  also requires the baseline guard evidence and a reproducible positive replay.
  `optimizer="none"` permits a screening-only study to verify a screened point.
- The approved adapter reads exports produced during one builder attempt.
  A builder that returns only a saved project needs an additional guarded
  solve/export recipe before it can supply measured outcomes.
- An interrupted externally submitted stage is recorded as `in_flight`. Consult
  the guard ledger and stage manifest before allocating the unused budget to a
  new campaign revision. Process termination does not cancel an external solve.



