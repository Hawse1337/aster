"""Associate explicitly requested response exports with the originating design."""
from copy import deepcopy

from .band_acceptance import _read_s1p_evidence
from .farfield import load_coverage_snapshots


class ConflictingSamples(ValueError):
    """Different values were attributed to the same measured coordinates."""


def evidence_run_id(row):
    parent = row.get("action_parent_run_id")
    if parent and row.get("action_kind") in {"frequency", "coverage"} and row.get("guard_run_id") == parent:
        return parent
    return row["run_id"]


def _coverage_exports(row, guard_id):
    samples = list(row.get("coverage_snapshots", []))
    for file in row.get("coverage_files", []):
        samples.extend(load_coverage_snapshots(file))
    if not samples:
        raise ValueError("missing recorded field export")
    # An imported snapshot is a cache. Re-read its bound file before combining exports.
    files = {}
    for s in samples:
        file = s.get("source_file")
        if not file or not s.get("sha256") or s.get("run_id") != guard_id:
            raise ValueError("coverage exports must identify the guard run and their hashed native files")
        files.setdefault(file, set()).add(s["sha256"])
    checked = []
    for file, hashes in files.items():
        records = load_coverage_snapshots(file)
        if any(r["run_id"] != guard_id or hashes != {r["sha256"]} or not r["solution"] or not r["sphere_name"]
               for r in records):
            raise ValueError("field export changed or lacks solution/sphere identity")
        checked.extend(records)
    return checked


def _s11_export(row, guard_id):
    manifest = row.get("touchstone") or {}
    if (manifest.get("run_id") != guard_id or
            any(not isinstance(manifest.get(k), str) or not manifest[k].strip()
                for k in ("solution", "reference_plane", "sha256"))):
        raise ValueError("S11 exports require the guard run, named solution, reference plane and hash")
    points, invalid, actual = _read_s1p_evidence(manifest["path"])
    if not points or invalid or actual["omitted_rows"] or actual["sha256"] != manifest["sha256"]:
        raise ValueError("incomplete or changed Touchstone export")
    return points, (manifest["solution"], manifest["reference_plane"]), actual


def _combine(kind, rows, guard_id):
    files = []
    if kind == "coverage":
        by_freq = {}
        identity = None
        for row in rows:
            for s in _coverage_exports(row, guard_id):
                key = (s["coordinate_system"], s["solution"], s["sphere_name"], s["quantity"])
                if identity is not None and key != identity:
                    raise ValueError("coverage exports use different coordinates, solutions, quantities or spheres")
                identity = key
                previous = by_freq.setdefault(s["frequency_ghz"], s)
                if previous["sphere"] != s["sphere"]:
                    raise ConflictingSamples("overlapping coverage exports disagree")
                files.append({"path": s["source_file"], "sha256": s["sha256"]})
        return {"coverage_files": [], "coverage_snapshots": list(by_freq.values())}, files

    by_freq = {}
    identity = None
    for row in rows:
        points, key, artifact = _s11_export(row, guard_id)
        if identity is not None and key != identity:
            raise ValueError("S11 exports use different solutions or reference planes")
        identity = key
        for f, value in points:
            if abs(by_freq.setdefault(f, value) - value) > 1e-8:
                raise ConflictingSamples("overlapping S11 exports disagree")
        files.append({"path": artifact["path"], "sha256": artifact["sha256"]})
    return {"touchstone": None, "s11_points": sorted(by_freq.items())}, files


def _observed(report, kind):
    if kind == "frequency":
        return set((report.get("band") or {}).get("supported_frequencies_ghz", ()))
    coverage = report.get("coverage") or {}
    if coverage.get("reason"):
        return set()
    return {r["frequency_ghz"] for r in coverage.get("rows", ()) if r["status"] in {"SAMPLED_PASS", "FAIL"}}


def assess_followups(rows, reports, assess):
    """Independent solves retain individual verdicts; only native exports of one solve combine."""
    by_id = {r["run_id"]: r for r in rows}
    report_by_id = {r["run_id"]: r for r in reports}
    children, groups, notes, updated, disputed = set(), {}, [], {}, set()
    for row in rows:
        kind, parent = row.get("action_kind"), row.get("action_parent_run_id")
        rid = row["run_id"]
        if (kind not in {"coverage", "frequency"} or parent not in report_by_id or parent == rid
                or row["params"] != by_id[parent]["params"]):
            continue
        target = "band" if kind == "frequency" else "coverage"
        if report_by_id[parent].get(target) is None:
            continue
        children.add(rid)
        if row.get("status") != "COMPLETED":
            notes.append({"run_id": rid, "anchor_run_id": parent, "kind": kind, "status": row.get("status")})
            continue
        if evidence_run_id(row) != parent or by_id[parent].get("guard_run_id", parent) != parent:
            measured = _observed(report_by_id[rid], kind)
            covered = bool(measured) and measured <= _observed(report_by_id[parent], kind)
            notes.append({"run_id": rid, "anchor_run_id": parent, "kind": kind,
                          "status": "ANCHOR_EXPORT_COMPLETE" if covered else "UNIFIED_EXPORT_REQUIRED",
                          "reason": "anchor contains these samples" if covered else
                          "independent solve; export all requested samples together from one solution"})
            continue
        groups.setdefault((parent, kind), []).append(row)

    for (parent, kind), additions in groups.items():
        anchor = by_id[parent]
        note = {"anchor_run_id": parent, "kind": kind, "capture_ids": [r["run_id"] for r in additions]}
        try:
            if any(not report_by_id[r["run_id"]]["base_pass"] for r in additions):
                raise ValueError("supplementary record lacks a passing case verdict")
            patch, files = _combine(kind, [anchor, *additions], parent)
            result = {**updated.get(parent, anchor), **patch}
            assessed = assess(result)
        except (KeyError, OSError, ValueError) as exc:
            if isinstance(exc, ConflictingSamples):
                disputed.add((parent, kind))
            notes.append({**note, "status": "UNIFIED_EXPORT_REQUIRED", "reason": str(exc)})
            continue
        updated[parent] = result
        report_by_id[parent] = assessed
        notes.append({**note, "status": "COMBINED", "files": files})
    for parent, kind in disputed:
        result = deepcopy(report_by_id[parent])
        result.update(complete=False, sampled_pass=False)
        if kind == "coverage":
            result["coverage"].update(status="INSUFFICIENT_EVIDENCE", metrics={}, reason="conflicting recorded samples")
            for key in ("coverage_margin_db", "min_realized_gain_dbi"):
                result["metrics"].pop(key, None)
        else:
            result["band"].update(coverage_complete=False, measured_pass=False, verdict="INSUFFICIENT_EVIDENCE")
            result["metrics"].pop("band_margin_db", None)
        report_by_id[parent] = result
    return [report_by_id[r["run_id"]] for r in reports], children, notes
