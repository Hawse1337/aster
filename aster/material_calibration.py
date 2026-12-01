"""Bind frequency-resolved printed dielectric coupon measurements to a material recipe."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from decimal import Decimal
from pathlib import Path
from statistics import fmean

from .optimization_gate import write_json_atomic


CONDITIONS = ("material", "batch", "process", "direction")
PROPERTIES = ("epsilon_r", "loss_tangent")
REQUIRED = (*CONDITIONS, "infill_percent", "coupon_id", "frequency_ghz", *PROPERTIES)


def _number(value, field):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def calibrate(path, *, source):
    """Import one material/batch/process/direction/infill condition per table.

    Each coupon supplies at most one paired observation per frequency. The mean is
    estimated independently at each sampled frequency; all contributing rows remain visible.
    """
    if source not in {"measured", "simulated"}:
        raise ValueError("source must be measured or simulated")
    path = Path(path)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    if set(REQUIRED) - set(headers) or len(set(headers)) != len(headers):
        raise ValueError(f"expected distinct CSV headers, including {', '.join(REQUIRED)}")
    condition = None
    by_frequency = {}
    coupons = set()
    try:
        for row in reader:
            if None in row or any(row[key] is None or not row[key].strip() for key in REQUIRED):
                raise ValueError("incomplete row or extra columns")
            if "source" in row and (row["source"] or "").strip().lower() != source:
                raise ValueError("row source conflicts with declared source")
            identity = {key: row[key].strip() for key in CONDITIONS}
            infill = _number(row["infill_percent"], "infill_percent")
            if not 0 <= infill <= 100:
                raise ValueError("infill_percent must be in [0, 100]")
            identity["infill_percent"] = infill
            if condition is not None and condition != identity:
                raise ValueError("different material, batch, process, direction or infill in one recipe")
            condition = identity
            coupon = row["coupon_id"].strip()
            frequency = _number(row["frequency_ghz"], "frequency_ghz")
            if frequency <= 0:
                raise ValueError("frequency_ghz must be positive")
            values = {key: _number(row[key], key) for key in PROPERTIES}
            if values["epsilon_r"] <= 0 or values["loss_tangent"] < 0:
                raise ValueError("passive dielectric requires positive epsilon_r and nonnegative loss_tangent")
            observations = by_frequency.setdefault(frequency, {})
            if coupon in observations:
                raise ValueError("duplicate frequency for one coupon")
            evidence = {key: row[key].strip() for key in ("measurement_id", "method", "instrument")
                        if row.get(key) and row[key].strip()}
            observations[coupon] = {**values, **evidence, "csv_line": reader.line_num}
            coupons.add(coupon)
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"{path.name}:{reader.line_num}: {exc}") from exc
    if not by_frequency:
        raise ValueError("empty coupon table")
    curve = []
    for frequency, observations in sorted(by_frequency.items()):
        mean = {key: fmean(point[key] for point in observations.values()) for key in PROPERTIES}
        curve.append({"frequency_ghz": frequency, "mean": mean, "samples": observations,
                      "missing_coupons": sorted(coupons - observations.keys())})
    recipe_id = hashlib.sha256(f"aster.material-calibration.v1:{source}:{digest}".encode()).hexdigest()
    return {"schema": "aster.material-calibration.v1", "recipe_id": recipe_id, "condition": condition,
            "source": source, "table": {"path": str(path.resolve()), "sha256": digest},
            "sampled_frequencies_ghz": sorted(by_frequency), "coupon_ids": sorted(coupons),
            "curve": curve}


def material_at_frequency(recipe, frequency_ghz, *, epsilon_parameter="epsilon_r",
                          loss_parameter="loss_tangent"):
    """Return nominal model parameters and correlated, observed offsets for the tolerance planner."""
    names = (epsilon_parameter, loss_parameter)
    if not all(isinstance(n, str) and n.strip() for n in names) or len(set(names)) != 2:
        raise ValueError("two distinct model parameter names are required")
    frequency = _number(frequency_ghz, "frequency_ghz")
    sample = next((p for p in recipe["curve"] if p["frequency_ghz"] == frequency), None)
    if sample is None:
        raise ValueError(f"no calibration at {frequency} GHz")
    nominal = {name: sample["mean"][key] for name, key in zip(names, PROPERTIES)}
    result = {"frequency_ghz": frequency, "recipe_id": recipe["recipe_id"],
              "nominal": nominal, "tolerance": None}
    if sample["missing_coupons"]:
        result["reason"] = "frequency is missing coupons: " + ", ".join(sample["missing_coupons"])
        return result
    scenarios = {}
    for coupon, values in sample["samples"].items():
        # Match the decimal arithmetic of the tolerance planner when applying each offset.
        offsets = {name: float(Decimal(str(values[key])) - Decimal(str(nominal[name])))
                   for name, key in zip(names, PROPERTIES)}
        scenarios["coupon:" + coupon] = offsets
    tolerances = {name: max(abs(d[name]) for d in scenarios.values()) for name in names}
    varying = {name: {"delta": delta, "unit": "1"} for name, delta in tolerances.items() if delta}
    if not varying:
        result["reason"] = "no observed between-coupon variation at this frequency"
        return result
    result["tolerance"] = {
        "tolerances": varying,
        "scenarios": {label: {name: values[name] for name in varying} for label, values in scenarios.items()},
    }
    return result


def plan_material_tolerance(space, nominal, recipe, frequency_ghz, *, epsilon_parameter="epsilon_r",
                            loss_parameter="loss_tangent", measurements=(), **study_options):
    """Bind the calibrated nominal to a model and plan paired coupon perturbations.

    Antenna results must identify this material recipe and frequency.
    Coupon measurements alone supply material inputs, not antenna performance or manufacturing yield.
    """
    from .robustness import plan_tolerance_study

    selected = material_at_frequency(recipe, frequency_ghz, epsilon_parameter=epsilon_parameter,
                                     loss_parameter=loss_parameter)
    if selected["tolerance"] is None:
        raise ValueError(selected["reason"])
    for name in selected["nominal"]:
        spec = space[name]
        if spec.kind != "float" or spec.unit not in ("", "1"):
            raise ValueError(f"{name} must be a dimensionless floating-point model parameter")
    compatible = [row for row in measurements
                  if row.get("material_recipe_id") == recipe["recipe_id"]
                  and row.get("material_frequency_ghz") == selected["frequency_ghz"]]
    plan = plan_tolerance_study(space, {**nominal, **selected["nominal"]}, **selected["tolerance"],
                                measurements=compatible, **study_options)
    plan["material_calibration"] = {"recipe_id": recipe["recipe_id"], "frequency_ghz": selected["frequency_ghz"],
                                    "source": recipe["source"], "condition": recipe["condition"],
                                    "table": recipe["table"]}
    return plan


def score_material_yield(recipe, frequency_ghz, measurements, *, process_id, sample_ids,
                         constraints, independent_random_sample, sample_source):
    """Score antenna performance from declared process draws linked to this calibration.

    sample_ids identify antennas or modeled antenna draws. Material coupon rows themselves
    supply neither a completed antenna observation nor a manufacturing sample.
    """
    from .robustness import score_process_yield

    selected = material_at_frequency(recipe, frequency_ghz)
    compatible = [row for row in measurements
                  if row.get("material_recipe_id") == recipe["recipe_id"]
                  and row.get("material_frequency_ghz") == selected["frequency_ghz"]
                  and row.get("sample_source") == sample_source]
    score = score_process_yield(compatible, process_id=process_id, sample_ids=sample_ids,
                                constraints=constraints, independent_random_sample=independent_random_sample,
                                sample_source=sample_source)
    score.update(material_recipe_id=recipe["recipe_id"], material_frequency_ghz=selected["frequency_ghz"])
    return score


def cli(parser):
    parser.add_argument("table", type=Path, help="CSV containing one calibration condition")
    parser.add_argument("--source", required=True, choices=("measured", "simulated"))
    parser.add_argument("--frequency-ghz", type=float, help="select one sampled frequency for a tolerance study")
    parser.add_argument("--epsilon-parameter", default="epsilon_r")
    parser.add_argument("--loss-parameter", default="loss_tangent")
    parser.add_argument("--output", type=Path)


def run_cli(args):
    if args.output and args.output.resolve() == args.table.resolve():
        raise ValueError("output would overwrite the coupon table")
    recipe = calibrate(args.table, source=args.source)
    if args.frequency_ghz is not None:
        recipe["selected"] = material_at_frequency(recipe, args.frequency_ghz,
                                                   epsilon_parameter=args.epsilon_parameter,
                                                   loss_parameter=args.loss_parameter)
    if args.output:
        write_json_atomic(args.output, recipe)
    else:
        print(json.dumps(recipe, indent=2, allow_nan=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cli(parser)
    try:
        return run_cli(parser.parse_args(argv))
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
