# Reassessing supplementary measurements

The `aster design-study` planner links a response-only follow-up to the original design using `action_parent_run_id`, `action_kind` (`frequency` or `coverage`) and matching design parameters within the selected case, recipe and builder revision. Use the existing `study_action_id` and `action_seconds` to attribute the action to a reservation. The resulting `followup_evidence` section records source identities and the disposition. The original response and the supplementary record remain inspectable.

For a separately solved follow-up, the planner records the observation and asks for a unified export from one saved solution when the two records cannot be combined. It suppresses further point requests of that kind for that anchor while this issue is outstanding. The follow-up capture cannot become a new search anchor or a second manufacturing repeat. To resolve the request, update the anchor's archived export to cover the required samples from the same solution and run the planner again.

When importing separately captured exports from **the same guard solve**, keep the anchor's guard run ID on the artifacts. Give the capture record its own unique `run_id` and set both `guard_run_id` and `action_parent_run_id` to the anchor's guard run ID. Preserve the case verdict and actual parameter values. The artifact requirements are:

- For `coverage`, supply `coverage_files` containing the native realized-gain JSON/CSV with recorded run, solution, sphere and coordinate system. The same snapshot reader verifies the metadata and hashes. The planner rechecks the source files before combining them. Overlapping grids must agree.
- For `frequency`, each record supplies a `touchstone` manifest with `path`, `sha256`, `run_id`, `solution` and `reference_plane`. The latter two are required to agree for cross-export combination. The parser verifies both byte digests and rejects malformed rows. Overlapping frequency samples must agree.

A `COMBINED` record lists capture IDs and file digests. `UNIFIED_EXPORT_REQUIRED` records the reason for unresolved, incompatible or conflicting data. A failed follow-up retains its terminal state in the diagnostics.

Measured `compare-strategies` callbacks should provide the real guard run ID and the available source flags in `Evaluation.origin`. The comparison ledger preserves these flags for replay and checks for conflicting dry, predicted, analytic and low-fidelity indicators when accepting measured results. Older ledgers remain readable under the same checks on their available fields.
