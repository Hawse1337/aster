# Offline network and material evidence

## Loading an antenna through a fixture

Put the S parameters of a two-port fixture in a Touchstone 1.x `.s2p` and the antenna reflection at its feed in a `.s1p`. Input files can use RI, MA or DB, and Hz through GHz. Two-port matrix order is S11, S21, S12, S22. Each row must contain a complete sample, optionally wrapped after a complex pair. The reader checks ordering, file types, reference impedance and frequency coverage. Both files must already use the same real reference impedance and physically coincident connection plane. Use the same connection-plane label for the two files. Aster does not shift reference planes or renormalize networks.

A synthetic fixture below represents an ideal matched connection.

```text
! fixture.s2p
# MHz S RI R 50
1000 0 0 1 0 1 0 0 0
2000 0 0 1 0 1 0 0 0
```

```text
! antenna.s1p
# GHz S DB R 50
1 -12 30
2 -16 -45
```

```shell
aster cascade fixture.s2p antenna.s1p --port1-plane analyzer --port2-plane feed --antenna-plane feed --fixture-source synthetic --antenna-source synthetic --frequencies-ghz 1 2 --output cascade.json
```

The result contains the antenna and loaded network S11 as complex pairs and dB. The synthetic connection preserves both input reflections. For a load on port 2, the reported input reflection is `S11 + S12*S21*Γ/(1−S22*Γ)`. Use `--load-port 1` with the antenna at the port 1 plane to reverse the fixture. An exact zero reflection is stored as `[0, 0]` and JSON `null` in the dB column.

Input source kinds, file hashes, reference impedances and plane labels follow the result. The result source is `DERIVED`. By default the requested grid is the union of the two files' frequencies. The optional list selects particular samples. Each selected frequency must exist in both inputs after unit conversion. The report includes any missing rows, known failures, the worst observed sample and a discrete verdict against `--threshold-db` (default −10). Exit status 0 means all requested samples were calculated, 1 means the report has gaps, and 2 indicates an input error. Use the JSON `sampled_pass` field to check the performance requirement.

## Calibrating a printed dielectric

Each CSV represents one material, batch, print process, measurement direction and infill setting. `process` identifies the printing recipe, including machine and settings where relevant. Use separate files for different conditions. Record one paired relative permittivity and loss tangent per coupon and frequency. Optional `measurement_id`, `instrument` and `method` columns link the extracted properties to the original measurement record. If a CSV includes `source`, its values must agree with the declared input source.

Synthetic example for `coupons.csv`

```csv
material,batch,process,direction,infill_percent,coupon_id,frequency_ghz,epsilon_r,loss_tangent,source
polymer,b01,print-v1,XY,60,C1,10,2.0,0.01,simulated
polymer,b01,print-v1,XY,60,C2,10,2.4,0.03,simulated
polymer,b01,print-v1,XY,60,C1,18,2.1,0.02,simulated
polymer,b01,print-v1,XY,60,C2,18,2.5,0.04,simulated
```

```shell
aster material-calibration coupons.csv --source simulated --frequency-ghz 10 --epsilon-parameter er --loss-parameter tand --output material.json
```

The recipe includes a hash of the input bytes, a recipe ID, the measured frequency grid, per-frequency means and the contributing coupon IDs and CSV line numbers. Use `--source measured` for observations from physical coupons. Selecting 10 GHz in this example gives nominal `er=2.2` and `tand=0.02`. Each coupon remains a paired material scenario. Selection accepts recorded frequencies only. Missing coupons or zero observed variation at the selected frequency leave the tolerance field empty with a reason. Calibrated values from one direction or frequency only describe that condition.

Use the selected nominal values in dimensionless floating-point model parameters. The generated `selected.tolerance` contains the `tolerances` and `scenarios` keys accepted by `plan_tolerance_study`. Apply these offsets to the matching `selected.nominal`. To bind the recipe and antenna measurements automatically, call the Python API.

```python
from aster.core import ParamSpace, ParamSpec
from aster.material_calibration import calibrate, plan_material_tolerance

recipe = calibrate("coupons.csv", source="simulated")
space = ParamSpace([ParamSpec("er", "1", 1, 4, 2), ParamSpec("tand", "1", 0, 0.1, 0.01)])
plan = plan_material_tolerance(space, space.default(), recipe, 10,
                               epsilon_parameter="er", loss_parameter="tand",
                               constraints={"peak_gain": (">=", 3.0)})
```

`plan["pending"]` contains the antenna scenarios awaiting measurement. To score subsequent runs, pass `measurements` with the normal tolerance-study fields plus `material_recipe_id` and `material_frequency_ghz`. For batches of independent antenna tests, `score_material_yield` additionally uses the declared process ID, sample IDs and explicit `sample_source` on each completed antenna result. The existing yield scorer estimates manufacturing yield only for declared independent manufactured samples. Coupon parameter spread alone generates no antenna yield estimate.
