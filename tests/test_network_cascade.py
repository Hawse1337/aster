import hashlib
import json
import math

import pytest

from aster.network_cascade import cascade, main


PLANES = dict(port1_plane="analyzer", port2_plane="feed", antenna_plane="feed")


def networks(tmp_path, fixture, antenna):
    s2p = tmp_path / "line.s2p"
    s1p = tmp_path / "load.s1p"
    s2p.write_text(fixture)
    s1p.write_text(antenna)
    return s2p, s1p


def test_complex_loaded_network_and_port_orientation(tmp_path):
    fixture, antenna = networks(tmp_path, "# MHz S RI R 75\n1000 .1 .1 .4 .2\n .3 -.2 .2 0\n",
                                "# GHz S MA R 75\n1 .5 90 ! complex load\n")
    load = 0.5j
    for port, input_reflection, load_reflection in ((2, .1+.1j, .2), (1, .2, .1+.1j)):
        plane = "feed" if port == 2 else "analyzer"
        result = cascade(fixture, antenna, port1_plane="analyzer", port2_plane="feed",
                         load_port=port, antenna_plane=plane, fixture_source="measured",
                         antenna_source="simulated")
        expected = input_reflection + (.4+.2j)*(.3-.2j)*load/(1-load_reflection*load)
        row = result["rows"][0]
        assert complex(*row["cascade_s11"]["ri"]) == pytest.approx(expected)
        assert complex(*row["antenna_s11"]["ri"]) == pytest.approx(load)
        assert result["result_plane"] == ("analyzer" if port == 2 else "feed")
        assert result["source"] == "DERIVED"
        assert result["fixture"]["sha256"] == hashlib.sha256(fixture.read_bytes()).hexdigest()
        assert result["antenna"]["reference_ohm"] == 75


def test_db_lossless_phase_delay_and_zero_match(tmp_path):
    fixture, antenna = networks(tmp_path,
        "# Hz S DB R 50\n1000000000 -inf 0 0 90 0 90 -inf 0\n2000000000 -inf 0 0 90 0 90 -inf 0\n",
        "# GHz S RI R 50\n1 .1 0\n2 0 0\n")
    result = cascade(fixture, antenna, **PLANES, threshold_db=-15)
    assert complex(*result["rows"][0]["cascade_s11"]["ri"]) == pytest.approx(-.1)
    assert result["rows"][0]["cascade_s11"]["db"] == pytest.approx(-20)
    assert result["rows"][1]["cascade_s11"] == {"ri": [0., 0.], "db": None}
    assert result["complete"] and result["sampled_pass"]
    json.dumps(result, allow_nan=False)


def test_grids_are_joined_by_frequency_without_nearest_substitution(tmp_path):
    fixture, antenna = networks(tmp_path, "# GHz S RI R 50\n1 0 0 1 0 1 0 0 0\n",
                                "# MHz S RI R 50\n1001 .5 0\n")
    report = cascade(fixture, antenna, **PLANES)
    assert not report["complete"] and report["sampled_pass"] is None
    assert [r["missing"] for r in report["rows"]] == [["antenna"], ["fixture"]]
    assert report["rows"][1]["antenna_s11"]["db"] == pytest.approx(20 * math.log10(.5))
    out = tmp_path / "report.json"
    assert main([str(fixture), str(antenna), "--port1-plane", "analyzer", "--port2-plane", "feed",
                 "--antenna-plane", "feed", "--frequencies-ghz", "1", "1.001", "--output", str(out)]) == 1
    assert json.loads(out.read_bytes())["passed_samples"] == 0


def test_observed_failure_survives_incomplete_coverage(tmp_path):
    fixture, antenna = networks(tmp_path, "1 0 0 1 0 1 0 0 0\n", "1 .8 0\n")
    result = cascade(fixture, antenna, frequencies_ghz=[1., 2.], **PLANES)
    assert result["sampled_pass"] is False and result["complete"] is False
    assert result["worst_observed_frequency_ghz"] == 1.
    assert result["failed_samples"] == 1


@pytest.mark.parametrize("fixture,antenna,overrides,error", [
    ("# GHz S MA R 50\n1 0 0 1 0 1 0 0 0", "# GHz S MA R 75\n1 0 0", {}, "impedances"),
    ("# GHz Z MA R 50\n1 0 0 1 0 1 0 0 0", "1 0 0", {}, "unsupported"),
    ("# GHz S RI R 50\n1 0 0 1 0 1 0 1 0", "# GHz S RI R 50\n1 1 0", {}, "singular"),
    ("1 0 0 1 0", "1 0 0", {}, "incomplete"),
    ("1 0 0 1 0\n2 0 0 1 0 1 0 0 0", "1 0 0", {}, "preceding sample"),
    ("1 0 0 1 0 1 0 0 0", "1 0 0\n1 0 0", {}, "distinct"),
    ("1 0 0 1 0 1 0 0 0", "1 0 0", {"antenna_plane": "other"}, "reference plane"),
    ("1 0 0 1 0 1 0 0 0", "1 0 0", {"frequencies_ghz": ["1", "1.0"]}, "distinct"),
])
def test_rejects_incompatible_evidence(tmp_path, fixture, antenna, overrides, error):
    s2p, s1p = networks(tmp_path, fixture, antenna)
    with pytest.raises(ValueError, match=error):
        cascade(s2p, s1p, **{**PLANES, **overrides})
