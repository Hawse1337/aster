"""Versioned, sampled E-plane sidelobe and full-azimuth pattern screening."""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .design_history import is_real_run
from .farfield import load_pattern_snapshots
from .pattern_acceptance import _grid

METHODS = ("outside_peak_exclusion", "first_peak_after_null", "fixed_shoulders")
QUANTITIES = ("dB(GainTotal)", "dB(RealizedGainTotal)")


@dataclass(frozen=True)
class PatternStudySpec:
    frequencies_ghz: tuple[float, ...]
    quantity: str
    coordinate_system: str
    cut_phi_deg: float = 0.
    max_step_deg: float = 5.
    exclusion_deg: float = 10.
    main_window_deg: tuple[float, float] = (75., 105.)
    left_shoulder_deg: tuple[float, float] = (15., 60.)
    right_shoulder_deg: tuple[float, float] = (120., 165.)
    horizon_half_width_deg: float = 10.
    sidelobe_limits_dbc: dict[str, float] = field(default_factory=dict)
    max_losing_azimuths: int | None = None
    frequency_limits: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self):
        if self.quantity not in QUANTITIES or not isinstance(self.coordinate_system, str) or not self.coordinate_system.strip():
            raise ValueError("specify an absolute gain quantity and coordinate system")
        if not self.frequencies_ghz or any(type(f) not in (int, float) or not math.isfinite(f) or f <= 0
                                            for f in self.frequencies_ghz):
            raise ValueError("expected positive finite frequencies")
        frequencies = sorted(self.frequencies_ghz)
        if any(b - a <= 1e-8 for a, b in zip(frequencies, frequencies[1:])):
            raise ValueError("requested frequencies overlap")
        if not (0 <= self.cut_phi_deg < 360 and 0 < self.max_step_deg < 180 and
                0 < self.exclusion_deg < 180 and 0 < self.horizon_half_width_deg < 90):
            raise ValueError("invalid cut, sampling step or exclusion angle")
        left, main, right = self.left_shoulder_deg, self.main_window_deg, self.right_shoulder_deg
        if any(len(window) != 2 for window in (left, main, right)) or not (
                0 <= left[0] < left[1] < main[0] < main[1] < right[0] < right[1] <= 180):
            raise ValueError("shoulder windows must flank the main window")
        validated = {}
        _validate_limits(self.sidelobe_limits_dbc, self.max_losing_azimuths)
        for key, policy in self.frequency_limits.items():
            freq = float(key)
            if freq not in frequencies or freq in validated or not isinstance(policy, dict) or set(policy) - {
                    "sidelobe_limits_dbc", "max_losing_azimuths"}:
                raise ValueError("invalid or duplicate per-frequency limits")
            _validate_limits(policy.get("sidelobe_limits_dbc", {}), policy.get("max_losing_azimuths"))
            validated[freq] = policy
        object.__setattr__(self, "frequency_limits", validated)

    def limits(self, frequency):
        policy = self.frequency_limits.get(frequency, {})
        return ({**self.sidelobe_limits_dbc, **policy.get("sidelobe_limits_dbc", {})},
                policy.get("max_losing_azimuths", self.max_losing_azimuths))


def _validate_limits(sidelobes, count):
    if not isinstance(sidelobes, dict) or set(sidelobes) - set(METHODS) or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in sidelobes.values()):
        raise ValueError("sidelobe limits must name a method and use finite dBc")
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("max_losing_azimuths must be a nonnegative integer")


def _first_side(flank):
    levels = []
    for gain in flank:
        if not levels or gain != levels[-1]:
            levels.append(gain)
    found_null = False
    for a, b, c in zip(levels, levels[1:], levels[2:]):
        if found_null and a < b > c:
            return b
        if a > b < c:
            found_null = True
    return None


def _cut_scores(theta, gains, spec):
    peak = max(gains)
    k = gains.index(peak)
    outside = [g for t, g in zip(theta, gains) if abs(t - theta[k]) > spec.exclusion_deg]
    sides = [_first_side(gains[:k + 1][::-1]), _first_side(gains[k:])]
    def window_max(window):
        return max((g for t, g in zip(theta, gains) if window[0] <= t <= window[1]), default=None)
    main, left, right = map(window_max, (spec.main_window_deg, spec.left_shoulder_deg, spec.right_shoulder_deg))
    return {"outside_peak_exclusion": max(outside) - peak if outside else None,
            "first_peak_after_null": max(sides) - peak if None not in sides else None,
            "fixed_shoulders": max(left, right) - main if None not in (main, left, right) else None}


def _score_frequency(snapshot, spec, frequency):
    theta, phi, gain = _grid(snapshot["sphere"])
    steps = [b-a for axis in (theta, [*phi, phi[0]+360]) for a, b in zip(axis, axis[1:])]
    if max(steps) > spec.max_step_deg + 1e-8:
        raise ValueError("sampled sphere is coarser than max_step_deg")
    columns = [j for j, p in enumerate(phi) if abs(p-spec.cut_phi_deg) <= 1e-8]
    if len(columns) != 1:
        raise ValueError("requested E-plane azimuth was not sampled")
    sll = _cut_scores(theta, [row[columns[0]] for row in gain], spec)
    inside = [i for i, t in enumerate(theta) if abs(t - 90) <= spec.horizon_half_width_deg]
    outside = [i for i, t in enumerate(theta) if abs(t - 90) > spec.horizon_half_width_deg]
    if not inside or not outside:
        raise ValueError("both the horizontal belt and its exterior must be sampled")
    margins = [max(gain[i][j] for i in inside) - max(gain[i][j] for i in outside) for j in range(len(phi))]
    worst = min(range(len(phi)), key=margins.__getitem__)
    losing = [p for p, margin in zip(phi, margins) if margin < -1e-8]
    limits, max_losing = spec.limits(frequency)
    statuses = [None if sll[m] is None else sll[m] <= limit for m, limit in limits.items()]
    if max_losing is not None:
        statuses.append(len(losing) <= max_losing)
    return {"frequency_ghz": snapshot["frequency_ghz"], "sidelobes_dbc": sll,
            "azimuth_count": len(phi), "losing_azimuths_deg": losing, "losing_count": len(losing),
            "worst_margin_db": margins[worst], "worst_phi_deg": phi[worst],
            "theta_deg": theta, "phi_deg": phi,
            "status": ("FAIL" if False in statuses else "INSUFFICIENT_EVIDENCE" if None in statuses
                       else "SAMPLED_PASS" if statuses else "SCORED"),
            "source_file": snapshot.get("source_file"), "sha256": snapshot.get("sha256")}


def score_patterns(snapshots, spec: PatternStudySpec):
    """Score the requested frequencies from one compatible native sphere and solve."""
    snapshots = list(snapshots)
    selected = []
    identity = {}
    for f in spec.frequencies_ghz:
        matches = [s for s in snapshots if abs(s["frequency_ghz"] - f) <= 1e-8]
        if not matches:
            selected.append({"frequency_ghz": f, "status": "INSUFFICIENT_EVIDENCE",
                             "reason": "missing requested frequency"})
            continue
        if len(matches) > 1:
            raise ValueError(f"ambiguous measured spheres at {f} GHz")
        sample = matches[0]
        if (sample.get("source") != "MEASURED" or not is_real_run(sample) or sample.get("quantity") != spec.quantity or
                sample.get("coordinate_system") != spec.coordinate_system or sample.get("coordinate_system_recorded") is False
                or sample.get("normalized") or sample.get("normalised")):
            raise ValueError("pattern origin, quantity or coordinate system differs from the profile")
        current = {k: sample.get(k) for k in ("run_id", "solution", "sphere_name", "recipe_id")}
        if any(not isinstance(current[k], str) or not current[k].strip() for k in ("run_id", "solution", "sphere_name")):
            raise ValueError("pattern input requires run_id, solution and sphere_name")
        if identity and current != identity:
            raise ValueError("pattern inputs refer to different solves, spheres or recipes")
        identity = current
        selected.append(_score_frequency(sample, spec, f))
    states = {r["status"] for r in selected}
    status = next(s for s in ("FAIL", "INSUFFICIENT_EVIDENCE", "SAMPLED_PASS", "SCORED") if s in states)
    return {"schema": "sampled-pattern-study-v1", "profile": asdict(spec), "identity": identity,
            "status": status, "rows": selected}


def compare_patterns(candidate, baseline):
    """Report paired deltas on identical measured grids and screening definitions."""
    proto = candidate["identity"]
    if not proto or not baseline["identity"]:
        raise ValueError("paired comparison requires measured data in each run")
    if (candidate["schema"] != baseline["schema"] or candidate["profile"] != baseline["profile"]
            or not isinstance(proto.get("recipe_id"), str) or not proto["recipe_id"].strip()
            or any(proto[k] != baseline["identity"][k] for k in ("solution", "sphere_name", "recipe_id"))
            or proto["run_id"] == baseline["identity"]["run_id"]):
        raise ValueError("paired comparison requires distinct runs, matching recipes, spheres, solutions and profiles")
    rows = []
    if len(candidate["rows"]) != len(baseline["rows"]):
        raise ValueError("paired frequencies differ")
    for a, b in zip(candidate["rows"], baseline["rows"]):
        if not a.get("theta_deg") or not b.get("theta_deg"):
            rows.append({"frequency_ghz": a["frequency_ghz"], "status": "INSUFFICIENT_EVIDENCE"})
            continue
        if any(a[k] != b[k] for k in ("frequency_ghz", "theta_deg", "phi_deg")):
            raise ValueError("paired frequencies or angular grids differ")
        rows.append({"frequency_ghz": a["frequency_ghz"], "baseline_file": b.get("source_file"),
                     "baseline_sha256": b.get("sha256"), "losing_count_change": a["losing_count"] - b["losing_count"],
                     "worst_margin_change_db": a["worst_margin_db"] - b["worst_margin_db"],
                     "sidelobe_change_db": {m: a["sidelobes_dbc"][m] - b["sidelobes_dbc"][m]
                      if None not in (a["sidelobes_dbc"][m], b["sidelobes_dbc"][m]) else None for m in METHODS}})
    incomplete = any(r.get("status") == "INSUFFICIENT_EVIDENCE" for r in rows)
    return {"baseline_run_id": baseline["identity"]["run_id"], "candidate_run_id": proto["run_id"],
            "status": "INSUFFICIENT_EVIDENCE" if incomplete else "SCORED", "rows": rows}


def _load_files(paths, spec):
    result = []
    for path in map(Path, paths):
        if path.suffix.lower() == ".json":
            manifest = json.loads(path.read_text(encoding="utf-8-sig"))
            if manifest.get("schema") == "aster-pattern-input-v1":
                for item in manifest["files"]:
                    metadata = {**manifest["metadata"], "sha256": item["sha256"]}
                    result.extend(load_pattern_snapshots(path.parent / item["path"], spec.quantity, csv_metadata=metadata))
                continue
        result.extend(load_pattern_snapshots(path, spec.quantity))
    return result


def cli(parser):
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--input", required=True, type=Path, nargs="+")
    parser.add_argument("--baseline", type=Path, nargs="+")
    parser.add_argument("--output", type=Path)


def run_cli(args):
    spec = PatternStudySpec(**json.loads(args.profile.read_text(encoding="utf-8-sig")))
    result = score_patterns(_load_files(args.input, spec), spec)
    if args.baseline:
        baseline = score_patterns(_load_files(args.baseline, spec), spec)
        result["paired_comparison"] = compare_patterns(result, baseline)
        if result["paired_comparison"]["status"] == "INSUFFICIENT_EVIDENCE" and result["status"] != "FAIL":
            result["status"] = "INSUFFICIENT_EVIDENCE"
    output = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(output + "\n")
    else:
        print(output)
    return {"SCORED": 0, "SAMPLED_PASS": 0, "FAIL": 1, "INSUFFICIENT_EVIDENCE": 2}[result["status"]]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cli(parser)
    raise SystemExit(run_cli(parser.parse_args()))
