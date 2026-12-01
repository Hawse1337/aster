"""Regressions for distinct sidelobe definitions and paired sampled-pattern screening."""
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from aster import pattern_study as patterns


def fixture():
    spec = patterns.PatternStudySpec([7, 8], "dB(GainTotal)", "Global", max_step_deg=30,
                                     sidelobe_limits_dbc={"fixed_shoulders": -8})
    theta = list(range(0, 181, 10))
    phi = list(range(0, 360, 30))
    cut = [-30, -20, -9, -15, -12, -10, -14, -3, -1, 0, -1, -3, -14, -10, -12, -15, -9, -20, -30]
    snapshots = [{"source": "MEASURED", "quantity": spec.quantity, "coordinate_system": "Global",
                  "frequency_ghz": f, "solution": "Setup : Sweep", "sphere_name": "Sphere", "run_id": "candidate",
                  "recipe_id": "recipe-a", "sphere": {"theta_deg": theta, "phi_deg": phi,
                                                      "gain_db": [[g]*len(phi) for g in cut]}} for f in (7,8)]
    return spec, snapshots


def test_three_methods_have_distinct_meanings_and_thresholds():
    spec, snaps = fixture()
    report = patterns.score_patterns(snaps, spec)
    assert report["status"] == "SAMPLED_PASS"
    assert report["rows"][0]["sidelobes_dbc"] == {
        "outside_peak_exclusion": -3, "first_peak_after_null": -10, "fixed_shoulders": -9}
    assert patterns.score_patterns(snaps, replace(spec, sidelobe_limits_dbc={"outside_peak_exclusion": -8}))["status"] == "FAIL"
    assert report["rows"][0]["worst_margin_db"] == 3.


def test_paired_frequency_azimuth_and_grid_identity():
    spec, snaps = fixture()
    control = patterns.score_patterns(snaps, spec)
    snaps = [{**s, "run_id": "next"} for s in snaps]
    snaps[1]["sphere"]["gain_db"][0][2] = 2
    changed = patterns.score_patterns(snaps, spec)
    assert changed["rows"][1]["losing_azimuths_deg"] == [60]
    assert patterns.compare_patterns(changed, control)["rows"][1]["losing_count_change"] == 1
    changed["identity"]["recipe_id"] = "another"
    with pytest.raises(ValueError, match="recipes"):
        patterns.compare_patterns(changed, control)
    assert patterns.score_patterns(snaps[:1], spec)["status"] == "INSUFFICIENT_EVIDENCE"
    with pytest.raises(ValueError, match="coarser"):
        patterns.score_patterns(snaps, replace(spec, max_step_deg=5))
    snaps[0]["quantity"] = "dB(RealizedGainTotal)"
    with pytest.raises(ValueError, match="quantity"):
        patterns.score_patterns(snaps, spec)


def test_missing_first_sidelobe_is_unknown_and_not_passing():
    spec, snaps = fixture()
    for s in snaps:
        s["sphere"]["gain_db"] = [[-abs(t-90)]*12 for t in s["sphere"]["theta_deg"]]
    assert patterns.score_patterns(snaps, replace(spec, sidelobe_limits_dbc={
        "first_peak_after_null": -3}))["status"] == "INSUFFICIENT_EVIDENCE"


def test_native_csv_legacy_manifest_and_hash(tmp_path):
    spec, snaps = fixture()
    csv = tmp_path/"saved.csv"
    text = "Theta [deg],Phi [deg],Freq [GHz],dB(GainTotal) []\n"
    for s in snaps:
        grid = s["sphere"]
        for i,t in enumerate(grid["theta_deg"]):
            for j,p in enumerate(grid["phi_deg"]):
                text += f"{t},{p},{s['frequency_ghz']},{grid['gain_db'][i][j]}\n"
    csv.write_bytes(text.encode())
    meta = {k:v for k,v in snaps[0].items() if k not in {"sphere", "frequency_ghz"}}
    data = {"schema":"aster-pattern-input-v1", "metadata":meta,
            "files":[{"path":"saved.csv","sha256":hashlib.sha256(csv.read_bytes()).hexdigest()}]}
    manifest = tmp_path/"manifest.json"
    manifest.write_text(json.dumps(data))
    loaded = patterns._load_files([manifest], spec)
    report = patterns.score_patterns(loaded, spec)
    assert report["rows"][0]["sha256"] == data["files"][0]["sha256"]
    profile = tmp_path/"profile.json"
    raw_profile = {"frequencies_ghz":[7,8], "coordinate_system":"Global", "quantity":spec.quantity,
                   "max_step_deg":30, "frequency_limits":{"7":{"sidelobe_limits_dbc":{"fixed_shoulders":-8}}}}
    profile.write_text(json.dumps(raw_profile))
    args = SimpleNamespace(profile=profile, input=[manifest], baseline=None, output=None)
    assert patterns.run_cli(args) == 0
    raw_profile["frequency_limits"]["7"]["sidelobe_limits_dbc"]["fixed_shoulders"] = -11
    profile.write_text(json.dumps(raw_profile))
    assert patterns.run_cli(args) == 1
    raw_profile.update(frequencies_ghz=[7,8,9], frequency_limits={})
    profile.write_text(json.dumps(raw_profile))
    assert patterns.run_cli(args) == 2
    csv.write_bytes(csv.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        patterns._load_files([manifest], spec)
