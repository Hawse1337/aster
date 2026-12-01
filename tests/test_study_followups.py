"""Combine only evidence re-exported from the same recorded solver run."""
import hashlib
import json

from test_design_study import row, setup_study


def test_one_point_independent_coverage_is_not_a_new_search_anchor():
    study = setup_study()
    anchor, child = row(study), row(study, "follow")
    anchor["coverage_snapshots"].pop(1)
    child.update(action_parent_run_id="r1", action_kind="coverage",
                 coverage_snapshots=child["coverage_snapshots"][1:2])
    result = study.plan([anchor, child], budget_seconds=10)
    assert result["nominal_front"] == []
    assert result["followup_evidence"][0]["status"] == "UNIFIED_EXPORT_REQUIRED"
    assert not [a for a in result["actions"] if a["kind"] == "coverage"]
    assert len(result["assessments"]) == 2
    unified = study.plan([row(study), child], budget_seconds=10)
    assert unified["nominal_front"] == ["r1"]
    assert unified["followup_evidence"][0]["status"] == "ANCHOR_EXPORT_COMPLETE"


def _field(path, freqs, *, solution="Setup : Sweep", gain=7.):
    data = {"source":"MEASURED", "quantity":"dB(RealizedGainTotal)", "run_id":"r1",
            "solution":solution, "sphere_name":"Main", "coordinate_system":"Global",
            "samples":[[f, t, p, gain] for f in freqs for t in (40,90) for p in (0,10,20)]}
    path.write_text(json.dumps(data))
    return str(path)


def test_native_field_exports_of_one_solution_close_anchor(tmp_path):
    study = setup_study()
    anchor, child = row(study), row(study, "capture")
    anchor.update(coverage_files=[_field(tmp_path/"anchor.json", [26,30])], coverage_snapshots=[])
    child.update(action_parent_run_id="r1", action_kind="coverage", guard_run_id="r1",
                 coverage_files=[_field(tmp_path/"extra.json",[28])], coverage_snapshots=[])
    result = study.plan([child, anchor], budget_seconds=10)
    assert result["nominal_front"] == ["r1"]
    note, = result["followup_evidence"]
    assert note["status"] == "COMBINED"
    assert len({f["sha256"] for f in note["files"]}) == 2
    for frequencies, solution, gain in [([26,28], "Setup : Sweep", 8.), ([28],"Other", 7.)]:
        child["coverage_files"] = [_field(tmp_path/"extra.json", frequencies, solution=solution, gain=gain)]
        unresolved = study.plan([anchor,child], budget_seconds=10)
        assert unresolved["nominal_front"] == []
        assert unresolved["followup_evidence"][0]["status"] == "UNIFIED_EXPORT_REQUIRED"


def _s1p(path, points):
    path.write_text("# GHz S DB R 50\n" + "".join(f"{f} {db} 0\n" for f,db in points))
    return {"path":str(path), "sha256":hashlib.sha256(path.read_bytes()).hexdigest(), "run_id":"r1",
            "solution":"Setup : Sweep", "reference_plane":"fixture-input"}


def test_s11_samples_merge_only_for_one_solution_and_reference_plane(tmp_path):
    study = setup_study()
    anchor, child = row(study), row(study, "capture")
    anchor.update(s11_points=[], touchstone=_s1p(tmp_path/"a.s1p", [(f,-15) for f in (26,27,29,30)]))
    child.update(action_parent_run_id="r1", action_kind="frequency", guard_run_id="r1",
                 s11_points=[], touchstone=_s1p(tmp_path/"b.s1p", [(28,-8)]), coverage_snapshots=[])
    result = study.plan([child, anchor], budget_seconds=10)
    assert result["nominal_front"] == []
    assert result["followup_evidence"][0]["status"] == "COMBINED"
    a = next(r for r in result["assessments"] if r["run_id"] == "r1")
    assert a["complete"] and a["band"]["worst_s11_db"] == -8.
    anchor["touchstone"] = _s1p(tmp_path/"a.s1p", [(f,-15) for f in range(26,31)])
    conflict = study.plan([child, anchor], budget_seconds=10)
    assert conflict["nominal_front"] == []
    assert not next(r for r in conflict["assessments"] if r["run_id"] == "r1")["complete"]
    child["touchstone"]["reference_plane"] = "antenna-port"
    result = study.plan([child, anchor], budget_seconds=10)
    assert result["followup_evidence"][0]["status"] == "UNIFIED_EXPORT_REQUIRED"
