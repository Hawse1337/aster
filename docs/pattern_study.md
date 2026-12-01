# Multi-frequency pattern screening

Run `aster pattern-study --profile profile.json --input candidate.json --baseline baseline.json --output comparison.json`. The optional output path must be new. Omit the baseline to score one run. A Python entry point is available as `python -m aster.pattern_study`. The exit codes are 0 for a scored or passing study, 1 for an observed violation and 2 for missing evidence in a scored study. Malformed inputs raise an error.

A profile can set limits globally or at specific frequencies. Each specified frequency needs a sampled full sphere from one solution, with the requested cut and maximum angular gap in both directions. All angles below are in degrees. Frequencies are GHz.

```json
{
  "quantity": "dB(GainTotal)",
  "coordinate_system": "Global",
  "frequencies_ghz": [10, 17, 18],
  "cut_phi_deg": 0,
  "max_step_deg": 5,
  "exclusion_deg": 10,
  "main_window_deg": [75, 105],
  "left_shoulder_deg": [15, 60],
  "right_shoulder_deg": [120, 165],
  "horizon_half_width_deg": 10,
  "frequency_limits": {
    "10": {"sidelobe_limits_dbc": {"fixed_shoulders": -12}},
    "18": {"max_losing_azimuths": 0}
  }
}
```

## Scoring methods

All three methods use the measured absolute gain on the named constant-phi cut. The method IDs and parameters travel with each report.

| Method ID | Returned level in dBc |
| --- | --- |
| `outside_peak_exclusion` | Maximum sample strictly outside the exclusion angle around the global peak, minus that peak. The lowest-theta maximum determines the peak angle when maxima tie. |
| `first_peak_after_null` | On each side of the global peak, find the first local minimum followed by a local maximum. Take the higher of the two maxima, relative to the peak. Equal successive samples form one plateau. A missing flank leaves the metric unknown. |
| `fixed_shoulders` | The largest sampled gain in either shoulder window, minus the largest sampled gain in the main window. Window bounds are inclusive. |

The azimuth check finds the strongest sample inside the horizontal belt centered on theta = 90° and the strongest sample outside it, independently for each phi. Their difference is the reported margin in dB. A value below −1e−8 dB counts as a loss. A paired comparison reports changes in loss count, worst margin and each sidelobe level, candidate minus baseline. A negative loss-count change or positive margin change is an improvement. These results describe the sampled frequencies and directions.

## Native inputs

Pass one or more files after `--input` or `--baseline`. Native CSV input uses Freq, Theta, Phi and the configured absolute gain column with units. Attach a sibling `<file>.csv.meta.json` with the byte SHA-256, `source: MEASURED`, `quantity`, `run_id`, `coordinate_system`, `solution`, and `sphere_name`. Provide the same measurement `recipe_id` in both datasets when comparing candidates. A paired report checks matching profile, recipe, solution name, sphere, frequencies and sampled coordinates, and requires different run IDs.

A native JSON snapshot carries the same identity fields and `samples` rows of `[GHz, theta_deg, phi_deg, absolute_gain_dBi]`. The requested quantity may be `dB(GainTotal)` or `dB(RealizedGainTotal)`. Select the physical quantity in the study profile. For absolute realized-gain coverage with the Guard, enable `evaluation.include_realized_gain_grid` in the solver spec and set `evaluation.realized_gain_sphere` if a specific sphere needs to be selected.

Historical CSVs can remain in place. Supply a manifest per run using the example below, substituting the recorded data identities and the SHA-256 of each original file. The importer validates each digest. The recipe identifies the common measurement procedure for the paired runs. Supply its actual identity from the archive.

```json
{
  "schema": "aster-pattern-input-v1",
  "metadata": {
    "source": "MEASURED",
    "quantity": "dB(GainTotal)",
    "coordinate_system": "Global",
    "run_id": "guard-run-123",
    "solution": "Setup1 : Sweep",
    "sphere_name": "Sphere",
    "recipe_id": "screen-v1"
  },
  "files": [{"path": "sphere.csv", "sha256": "<64 lowercase hex digits>"}]
}
```
