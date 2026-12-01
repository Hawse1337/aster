"""Refer an antenna reflection coefficient through a two-port fixture at common samples."""
from __future__ import annotations

import argparse
import cmath
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .optimization_gate import write_json_atomic
from .touchstone import FORMATS, FREQUENCY_TO_GHZ


SOURCES = ("measured", "simulated", "synthetic", "unknown")


def _options(tokens):
    defaults = {"unit": "GHZ", "format": "MA", "reference": 50.0}
    seen = set()
    tokens = iter(tokens)
    for token in tokens:
        if token in FREQUENCY_TO_GHZ:
            field, value = "unit", token
        elif token in FORMATS:
            field, value = "format", token
        elif token == "S":
            field, value = "parameter", token
        elif token == "R":
            field, value = "reference", float(next(tokens, "nan"))
            if not math.isfinite(value) or value <= 0:
                raise ValueError("reference impedance must be real, positive and finite")
        else:
            raise ValueError(f"unsupported S-parameter Touchstone option {token!r}")
        if field in seen:
            raise ValueError(f"repeated Touchstone option {field!r}")
        seen.add(field)
        defaults[field] = value
    return defaults


def _coefficient(first, second, representation):
    a, b = float(first), float(second)
    if representation == "DB" and a == -math.inf and math.isfinite(b):
        return 0j
    if not math.isfinite(a) or not math.isfinite(b):
        raise ValueError("nonfinite S-parameter")
    if representation == "RI":
        return complex(a, b)
    if representation == "MA" and a < 0:
        raise ValueError("negative S-parameter magnitude")
    magnitude = 10.0 ** (a / 20.0) if representation == "DB" else a
    return cmath.rect(magnitude, math.radians(b))


def _ghz(value, scale=1):
    try:
        number = Decimal(str(value)) * Decimal(str(scale))
        if not number.is_finite() or number < 0 or not math.isfinite(float(number)):
            raise ValueError("frequency must be finite and nonnegative")
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError(f"invalid frequency {value!r}") from exc
    return number


def _network(path, ports, source):
    path = Path(path)
    if path.suffix.lower() != f".s{ports}p":
        raise ValueError(f"expected a {ports}-port .s{ports}p file at {path}")
    if source not in SOURCES:
        raise ValueError(f"invalid input source {source!r}")
    raw = path.read_bytes()
    options = _options([])
    samples = {}
    pending = []
    previous = None
    header_seen = False
    width = 1 + 2 * ports * ports
    for line_number, line in enumerate(raw.decode("utf-8-sig").splitlines(), 1):
        line = line.partition("!")[0].strip()
        if not line:
            continue
        try:
            if line.startswith("#"):
                if header_seen or samples or pending:
                    raise ValueError("unexpected option line inside network data")
                options = _options(line[1:].upper().split())
                header_seen = True
                continue
            if line.startswith("["):
                raise ValueError("expected Touchstone 1.x full matrix network data")
            fields = line.split()
            if pending and len(fields) % 2:
                raise ValueError("new frequency before the preceding sample was complete")
            pending.extend(fields)
            if len(pending) < width:
                if len(pending) % 2 == 0:
                    raise ValueError("incomplete complex pair")
                continue
            if len(pending) != width:
                raise ValueError(f"expected {width} values per frequency")
            freq = _ghz(pending[0], FREQUENCY_TO_GHZ[options["unit"]])
            if previous is not None and freq <= previous:
                raise ValueError("expected distinct, increasing frequencies")
            samples[freq] = tuple(_coefficient(pending[i], pending[i + 1], options["format"])
                                  for i in range(1, width, 2))
            previous = freq
            pending = []
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{path.name}:{line_number}: {exc}") from exc
    if not samples or pending:
        raise ValueError(f"{path.name}: empty or incomplete network data")
    return samples, {"path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest(),
                     "source": source, "ports": ports, "format": options["format"],
                     "frequency_unit": options["unit"], "reference_ohm": options["reference"],
                     "sample_count": len(samples)}


def _reflection(value):
    if not cmath.isfinite(value):
        raise ValueError("nonfinite calculated S11")
    magnitude = abs(value)
    if not math.isfinite(magnitude):
        raise ValueError("nonfinite calculated reflection magnitude")
    return {"ri": [value.real, value.imag], "db": 20 * math.log10(magnitude) if magnitude else None}


def cascade(fixture, antenna, *, port1_plane, port2_plane, antenna_plane, load_port=2,
            frequencies_ghz=None, threshold_db=-10.0, fixture_source="unknown",
            antenna_source="unknown"):
    """Return the reflection at the fixture input with its other port loaded by the antenna.

    Frequency matching is exact after conversion to GHz. Omitted frequencies default to the
    union of input samples. A missing input leaves that row incomplete. A zero reflection has
    a JSON-null dB value and explicit complex zero.
    """
    planes = (port1_plane, port2_plane)
    if type(load_port) is not int or load_port not in (1, 2):
        raise ValueError("load_port must be 1 or 2")
    if any(not isinstance(p, str) or not p.strip() for p in (*planes, antenna_plane)):
        raise ValueError("all reference planes must be named")
    if planes[load_port - 1] != antenna_plane:
        raise ValueError("antenna reference plane differs from the connected fixture port")
    if type(threshold_db) not in (int, float) or not math.isfinite(threshold_db):
        raise ValueError("threshold_db must be finite")
    fixture_data, fixture_meta = _network(fixture, 2, fixture_source)
    antenna_data, antenna_meta = _network(antenna, 1, antenna_source)
    if fixture_meta["reference_ohm"] != antenna_meta["reference_ohm"]:
        raise ValueError("reference impedances differ; renormalize the source networks first")
    if frequencies_ghz is None:
        frequencies = sorted(fixture_data.keys() | antenna_data.keys())
    else:
        frequencies = sorted(_ghz(f) for f in frequencies_ghz)
        if not frequencies or len(set(frequencies)) != len(frequencies):
            raise ValueError("requested frequencies must be nonempty and distinct")
    rows = []
    passed = 0
    for f in frequencies:
        missing = [name for name, network in (("fixture", fixture_data), ("antenna", antenna_data))
                   if f not in network]
        load = antenna_data[f][0] if f in antenna_data else None
        row = {"frequency_ghz": float(f), "missing": missing,
               "antenna_s11": _reflection(load) if load is not None else None,
               "cascade_s11": None, "passes": None}
        if not missing:
            # Touchstone 1.x two-port order: S11, S21, S12, S22.
            s11, s21, s12, s22 = fixture_data[f]
            if load_port == 1:
                s11, s22 = s22, s11
            denominator = 1 - s22 * load
            if abs(denominator) <= 1e-12:
                raise ValueError(f"singular fixture termination at {f} GHz")
            result = _reflection(s11 + s12 * s21 * load / denominator)
            row["cascade_s11"] = result
            row["passes"] = result["db"] is None or result["db"] <= threshold_db
            passed += int(row["passes"])
        rows.append(row)
    complete = all(not row["missing"] for row in rows)
    evaluated = [row for row in rows if row["cascade_s11"] is not None]
    worst = max(evaluated, key=lambda row: abs(complex(*row["cascade_s11"]["ri"])), default=None)
    failed = len(evaluated) - passed
    return {"schema": "aster.network-cascade.v1", "source": "DERIVED",
            "scope": "requested_frequency_samples", "fixture": fixture_meta, "antenna": antenna_meta,
            "fixture_planes": {"1": port1_plane, "2": port2_plane}, "antenna_plane": antenna_plane,
            "load_port": load_port, "result_plane": planes[2 - load_port], "threshold_db": threshold_db,
            "complete": complete, "passed_samples": passed, "failed_samples": failed,
            "requested_samples": len(rows), "worst_observed_s11_db": worst["cascade_s11"]["db"] if worst else None,
            "worst_observed_frequency_ghz": worst["frequency_ghz"] if worst else None,
            "sampled_pass": False if failed else (True if complete else None), "rows": rows}


def cli(parser):
    parser.add_argument("fixture", type=Path)
    parser.add_argument("antenna", type=Path)
    for flag in ("port1-plane", "port2-plane", "antenna-plane"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--load-port", type=int, choices=(1, 2), default=2)
    parser.add_argument("--frequencies-ghz", nargs="+")
    parser.add_argument("--threshold-db", type=float, default=-10.0)
    parser.add_argument("--fixture-source", choices=SOURCES, default="unknown")
    parser.add_argument("--antenna-source", choices=SOURCES, default="unknown")
    parser.add_argument("--output", type=Path)


def run_cli(args):
    if args.output and args.output.resolve() in (args.fixture.resolve(), args.antenna.resolve()):
        raise ValueError("output would overwrite an input network")
    result = cascade(args.fixture, args.antenna, port1_plane=args.port1_plane,
                     port2_plane=args.port2_plane, antenna_plane=args.antenna_plane,
                     load_port=args.load_port, frequencies_ghz=args.frequencies_ghz,
                     threshold_db=args.threshold_db, fixture_source=args.fixture_source,
                     antenna_source=args.antenna_source)
    if args.output:
        write_json_atomic(args.output, result)
    else:
        print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["complete"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cli(parser)
    try:
        return run_cli(parser.parse_args(argv))
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
