# -*- coding: utf-8 -*-
"""General physics pre-registration helpers.

This module is deliberately independent of any specific antenna.  It provides:

* a JSON contract template (band, mechanisms, predictions, invariants,
  falsification tests);
* deterministic textbook calculators (coax/bicone impedance, lambda, Bragg
  notch, aperture gain bound);
* structural validation and a pre-registered-prediction audit against S11.

The guard's physics gate decides whether a contract exists and is complete.
The project supplies the numbers; the agent may not silently replace them after
seeing a solve.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1
REQUIRED_KEYS = (
    "schema_version",
    "case_id",
    "band_ghz",
    "mechanisms",
    "predictions",
    "invariants",
    "falsification_tests",
)


class PhysicsContractError(ValueError):
    """Invalid contract or physically impossible input."""


def _require_positive(value: float, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise PhysicsContractError("%s must be a positive finite number" % name)
    return number


def coax_z0(a_mm: float, b_mm: float, eps_r: float = 1.0) -> float:
    """TEM coaxial-line impedance in ohms (a=inner radius, b=outer radius)."""
    a = _require_positive(a_mm, "a_mm")
    b = _require_positive(b_mm, "b_mm")
    eps = _require_positive(eps_r, "eps_r")
    if a >= b:
        raise PhysicsContractError("coax requires inner radius a < outer radius b")
    return 60.0 * math.log(b / a) / math.sqrt(eps)


def biconic_z0(half_angle_deg: float) -> float:
    """TEM biconical-line impedance in ohms for a half angle in degrees."""
    theta = _require_positive(half_angle_deg, "half_angle_deg")
    if theta >= 180.0:
        raise PhysicsContractError("half angle must be below 180 deg")
    return 120.0 * math.log(1.0 / math.tan(math.radians(theta) / 2.0))


def lambda_mm(frequency_ghz: float, eps_eff: float = 1.0) -> float:
    """Free-space (or effective-medium) wavelength in mm."""
    f = _require_positive(frequency_ghz, "frequency_ghz")
    eps = _require_positive(eps_eff, "eps_eff")
    return 299.792458 / (f * math.sqrt(eps))


def quarter_wave_mm(frequency_ghz: float, eps_eff: float = 1.0) -> float:
    return lambda_mm(frequency_ghz, eps_eff) / 4.0


def bragg_notch_ghz(pitch_mm: float, n_eff: float = 1.0) -> float:
    """First-order normal-incidence Bragg frequency for a periodic structure."""
    pitch = _require_positive(pitch_mm, "pitch_mm")
    n = _require_positive(n_eff, "n_eff")
    return 299.792458 / (2.0 * pitch * n)


def aperture_gain_bound_dbi(area_mm2: float, frequency_ghz: float) -> float:
    """Directivity bound for a uniformly illuminated aperture (dBi)."""
    area = _require_positive(area_mm2, "area_mm2")
    lam = lambda_mm(frequency_ghz)
    gain = 4.0 * math.pi * area / (lam * lam)
    return 10.0 * math.log10(max(gain, 1e-12))


def fractional_bandwidth_ghz(low_ghz: float, high_ghz: float) -> float:
    low = _require_positive(low_ghz, "low_ghz")
    high = _require_positive(high_ghz, "high_ghz")
    if low >= high:
        raise PhysicsContractError("band_ghz must have low < high")
    return (high - low) / ((high + low) / 2.0)


def template(case_id: str, band_ghz: Sequence[float]) -> dict[str, Any]:
    """Return a valid-shaped starter contract.

    The numeric predictions are intentionally empty placeholders: the contract
    must be edited with project-specific values before a real run.
    """
    if not case_id or not str(case_id).strip():
        raise PhysicsContractError("case_id is required")
    if len(band_ghz) != 2:
        raise PhysicsContractError("band_ghz must be [low, high]")
    low, high = float(band_ghz[0]), float(band_ghz[1])
    fractional_bandwidth_ghz(low, high)
    return {
        "schema_version": SCHEMA_VERSION,
        "case_id": str(case_id),
        "band_ghz": [low, high],
        "mechanisms": {
            "dominant": {"type": "TODO", "note": "TEM / dipole / leaky-wave / cavity"}
        },
        "dimensionless_scales": {
            "lambda_mm_at_low": lambda_mm(low),
            "lambda_mm_at_high": lambda_mm(high),
        },
        "predictions": {
            "s11": {
                "expected_features": [
                    {
                        "kind": "resonance",
                        "f_ghz": (low + high) / 2.0,
                        "depth_db": -10.0,
                        "bandwidth_ghz": (high - low) / 4.0,
                        "tolerance_ghz": 1.0,
                        "mechanism": "TODO",
                    }
                ]
            },
            "pattern": {"note": "TODO: expected peak angle, HPBW, symmetry"},
        },
        "invariants": [
            "|S11| <= 1 (passive)",
            "symmetric model must have symmetric azimuth pattern",
        ],
        "falsification_tests": [
            "a parameter change that does not move the predicted feature falsifies the stated mechanism",
            "unconverged adaptive mesh invalidates any bandwidth interpretation",
        ],
        "unknowns": ["TODO"],
    }


def _nonempty(value: Any) -> bool:
    return isinstance(value, (list, dict, str)) and bool(value)


def validate_contract(data: Mapping[str, Any]) -> dict[str, Any]:
    """Structural validation.  Raises PhysicsContractError on a bad contract."""
    if not isinstance(data, Mapping):
        raise PhysicsContractError("contract must be a JSON object")
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise PhysicsContractError("contract missing keys: %s" % ", ".join(missing))
    try:
        version = int(data["schema_version"])
    except (TypeError, ValueError):
        raise PhysicsContractError("schema_version must be an integer")
    if version != SCHEMA_VERSION:
        raise PhysicsContractError("unsupported schema_version: %s" % version)
    if not str(data.get("case_id") or "").strip():
        raise PhysicsContractError("case_id must be non-empty")
    band = data.get("band_ghz")
    if not isinstance(band, (list, tuple)) or len(band) != 2:
        raise PhysicsContractError("band_ghz must be [low, high]")
    fractional_bandwidth_ghz(float(band[0]), float(band[1]))
    for key in ("mechanisms", "predictions"):
        if not _nonempty(data.get(key)):
            raise PhysicsContractError("%s must be non-empty" % key)
    for key in ("invariants", "falsification_tests"):
        if not isinstance(data.get(key), list) or not data[key]:
            raise PhysicsContractError("%s must be a non-empty list" % key)
    return json.loads(json.dumps(dict(data), ensure_ascii=False))


def load_contract(path: str | Path) -> dict[str, Any]:
    file = Path(path)
    if not file.is_file():
        raise PhysicsContractError("contract not found: %s" % file)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PhysicsContractError("cannot read contract %s: %r" % (file, exc)) from exc
    return validate_contract(data)


def _nearest_feature(points: Sequence[tuple[float, float]], f_ghz: float,
                     tolerance_ghz: float) -> tuple[float, float] | None:
    hits = [point for point in points if abs(point[0] - f_ghz) <= tolerance_ghz]
    if not hits:
        return None
    # A resonance is represented by a local minimum; a reflection/other
    # feature is sampled at the nearest frequency, not by the deepest value.
    return min(hits, key=lambda point: abs(point[0] - f_ghz))


def _resonance_feature(points: Sequence[tuple[float, float]], f_ghz: float,
                       tolerance_ghz: float) -> tuple[float, float] | None:
    hits = [point for point in points if abs(point[0] - f_ghz) <= tolerance_ghz]
    if not hits:
        return None
    return min(hits, key=lambda point: point[1])


def audit_s11(contract: Mapping[str, Any], points: Iterable[Any]) -> dict[str, Any]:
    """Compare pre-registered S11 features with observed (frequency, dB) points.

    This is a coarse evidence check, not a replacement for a reviewer.  It
    returns CONTRADICTION when a predicted feature is outside its tolerance or
    when the data violates a passive/invariant bound.
    """
    data = validate_contract(contract)
    observed: list[tuple[float, float]] = []
    for point in points:
        if isinstance(point, Mapping):
            f, value = point.get("frequency_ghz"), point.get("s11_db")
        else:
            try:
                f, value = point[0], point[1]
            except (TypeError, IndexError):
                continue
        try:
            frequency, s11 = float(f), float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(frequency) and math.isfinite(s11) and frequency > 0:
            observed.append((frequency, s11))
    observed.sort()
    checks: list[dict[str, Any]] = []
    if not observed:
        return {"status": "INSUFFICIENT", "checks": [], "observed_points": 0}
    for feature in (data["predictions"].get("s11") or {}).get("expected_features") or []:
        if not isinstance(feature, Mapping):
            continue
        try:
            f_ghz = float(feature["f_ghz"])
            tolerance = float(feature.get("tolerance_ghz", 1.0))
            expected_depth = feature.get("depth_db")
            expected_value = feature.get("expected_s11_db")
        except (KeyError, TypeError, ValueError):
            continue
        kind = str(feature.get("kind", "feature"))
        found = (
            _resonance_feature(observed, f_ghz, tolerance)
            if kind == "resonance"
            else _nearest_feature(observed, f_ghz, tolerance)
        )
        if found is None:
            checks.append({
                "kind": kind,
                "predicted_f_ghz": f_ghz,
                "passed": False,
                "reason": "no observed sample within tolerance",
            })
            continue
        passed = True
        if expected_depth is not None:
            try:
                # Simulator S11 is negative dB; allow either sign in the contract.
                expected = abs(float(expected_depth))
                passed = abs(found[1]) >= expected * 0.5
            except (TypeError, ValueError):
                pass
        if expected_value is not None and passed:
            try:
                passed = abs(found[1] - float(expected_value)) <= 3.0
            except (TypeError, ValueError):
                pass
        checks.append({
            "kind": kind,
            "predicted_f_ghz": f_ghz,
            "observed_f_ghz": found[0],
            "observed_s11_db": found[1],
            "passed": passed,
        })
    invariant_checks = []
    if any(value > 0.0 for _, value in observed):
        invariant_checks.append({"invariant": "|S11| <= 1", "passed": False})
    else:
        invariant_checks.append({"invariant": "|S11| <= 1", "passed": True})
    failed = [check for check in checks if not check.get("passed")] + [
        check for check in invariant_checks if not check.get("passed")
    ]
    status = "CONTRADICTION" if failed else ("CONSISTENT" if checks else "INSUFFICIENT")
    return {
        "status": status,
        "checks": checks,
        "invariants": invariant_checks,
        "observed_points": len(observed),
    }


# --------------------------------------------------------------------------- CLI

def cli_init(parser) -> None:
    sub = parser.add_subparsers(dest="physics_command", required=True)
    make = sub.add_parser("template", help="write a starter physics_contract.json")
    make.add_argument("--case-id", required=True)
    make.add_argument("--band", type=float, nargs=2, metavar=("LOW_GHZ", "HIGH_GHZ"), required=True)
    make.add_argument("--out", type=Path, required=True)
    validate = sub.add_parser("validate", help="validate a physics contract")
    validate.add_argument("contract", type=Path)
    audit = sub.add_parser("audit", help="compare a contract with S11 samples")
    audit.add_argument("contract", type=Path)
    audit.add_argument("--s1p", type=Path, required=True)


def cli_run(args) -> int:
    if args.physics_command == "template":
        contract = template(args.case_id, args.band)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(contract, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        print(str(args.out))
        return 0
    if args.physics_command == "validate":
        data = load_contract(args.contract)
        print(json.dumps({"valid": True, "case_id": data.get("case_id")}, ensure_ascii=False))
        return 0
    if args.physics_command == "audit":
        from .touchstone import read_touchstone

        data = load_contract(args.contract)
        points = read_touchstone(args.s1p)
        result = audit_s11(data, points)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "CONSISTENT" else 1
    raise SystemExit("unknown physics command")
