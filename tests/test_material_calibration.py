import hashlib
import json

import pytest

from aster.core import ParamSpace, ParamSpec
from aster.material_calibration import (
    calibrate, main, material_at_frequency, plan_material_tolerance, score_material_yield,
)


HEADER = "material,batch,process,direction,infill_percent,coupon_id,frequency_ghz,epsilon_r,loss_tangent,source"
A = "polymer,b01,print-v1,XY,60,C1,10,2.0,.01,simulated"
B = "polymer,b01,print-v1,XY,60,C2,10,2.4,.03,simulated"
C = "polymer,b01,print-v1,XY,60,C1,18,2.1,.02,simulated"


def table(tmp_path, *rows):
    path = tmp_path / "coupons.csv"
    path.write_text("\n".join([HEADER, *rows]))
    return path


def test_calibrated_nominal_and_correlated_tolerance_scenarios(tmp_path):
    path = table(tmp_path, A, B, C)
    recipe = calibrate(path, source="simulated")
    assert recipe["table"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert recipe["condition"] == dict(material="polymer", batch="b01", process="print-v1",
                                       direction="XY", infill_percent=60.)
    assert recipe["curve"][0]["samples"]["C1"]["csv_line"] == 2
    selection = material_at_frequency(recipe, 10, epsilon_parameter="er", loss_parameter="loss")
    assert selection["nominal"] == {"er": 2.2, "loss": .02}
    space = ParamSpace([ParamSpec("er", "1", 1., 4., 2.), ParamSpec("loss", "", 0., .1, .01)])
    measurements = [dict(status="COMPLETED", run_id="same", params={"er": 2., "loss": .01},
                         metrics={"peak_gain": 4.}, material_recipe_id=recipe["recipe_id"],
                         material_frequency_ghz=10.)]
    unrelated = {**measurements[0], "params": {"er": 2.4, "loss": .03},
                 "material_recipe_id": "another-batch"}
    result = plan_material_tolerance(space, space.default(), recipe, 10, epsilon_parameter="er",
                                     loss_parameter="loss", keys=["peak_gain"],
                                     measurements=[*measurements, unrelated])
    assert result["material_calibration"]["recipe_id"] == recipe["recipe_id"]
    cases = {r["name"]: r for r in result["scenarios"]}
    assert cases["nominal"]["params"] == selection["nominal"]
    assert cases["coupon:C1"]["status"] == "verified"
    assert cases["coupon:C2"]["params"] == {"er": 2.4, "loss": .03}
    assert cases["coupon:C2"]["status"] == "missing"
    assert result["manufacturing_yield"] is None
    assert "C2" in material_at_frequency(recipe, 18)["reason"]
    with pytest.raises(ValueError, match="no calibration"):
        material_at_frequency(recipe, 12)
    with pytest.raises(ValueError, match="no calibration"):
        material_at_frequency(recipe, 22)


@pytest.mark.parametrize("bad", [
    B.replace("b01", "b02"), B.replace("XY", "Z"), B.replace("60", "65"),
    B.replace("60", "120"), B.replace("2.4", "nan"), B.replace("2.4", "-1"),
    B.replace(".03", "-.03"), B.replace(",10,", ",0,"), B.replace("C2", "C1"),
    B.replace("simulated", "measured"), B.replace("polymer,", ","),
])
def test_refuses_mixed_conditions_duplicate_or_nonphysical_values(tmp_path, bad):
    with pytest.raises(ValueError):
        calibrate(table(tmp_path, A, bad), source="simulated")


def test_one_coupon_keeps_recipe_and_establishes_no_process_spread(tmp_path):
    path = table(tmp_path, A)
    out = tmp_path / "recipe.json"
    assert main([str(path), "--source", "simulated", "--frequency-ghz", "10", "--output", str(out)]) == 0
    recipe = json.loads(out.read_bytes())
    assert recipe["selected"]["nominal"] == {"epsilon_r": 2., "loss_tangent": .01}
    assert recipe["selected"]["tolerance"] is None
    with pytest.raises(SystemExit):
        main([str(path), "--source", "measured"])
    with pytest.raises(SystemExit):
        main([str(path), "--source", "simulated", "--output", str(path)])
    assert path.read_text().startswith(HEADER)


def test_yield_counts_linked_antenna_samples_only(tmp_path):
    recipe = calibrate(table(tmp_path, A, B), source="simulated")
    rows = [{"status": "COMPLETED", "metrics": {"peak_gain": 5.}, "sample_id": "D1",
             "process_id": "antenna-v2", "sample_source": "simulated",
             "material_recipe_id": recipe["recipe_id"], "material_frequency_ghz": 10.}]
    options = dict(process_id="antenna-v2", sample_ids=["D1"], constraints={"peak_gain": (">=", 3.)},
                   independent_random_sample=True, sample_source="simulated")
    score = score_material_yield(recipe, 10., rows, **options)
    assert score["modeled_yield"] == 1. and score["manufacturing_yield"] is None
    unlinked = score_material_yield(recipe, 10., [{**rows[0], "material_frequency_ghz": 18.}], **options)
    assert unlinked["unresolved"] == ["D1"] and unlinked["modeled_yield"] is None
