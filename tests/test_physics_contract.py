"""Generic physics pre-registration contract tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aster import physics_contract as pc


class CalculatorTests(unittest.TestCase):
    def test_coax_50_ohm(self):
        # 60*ln(1.2/0.521) ~= 49.9 ohm for an air line.
        self.assertAlmostEqual(pc.coax_z0(0.521, 1.2), 49.9, delta=0.5)

    def test_biconic_impedance_is_finite(self):
        self.assertGreater(pc.biconic_z0(67.0), 0.0)

    def test_lambda_and_quarter_wave(self):
        self.assertAlmostEqual(pc.lambda_mm(28.0), 10.706, delta=0.01)
        self.assertAlmostEqual(pc.quarter_wave_mm(28.0), pc.lambda_mm(28.0) / 4.0)


class ContractTests(unittest.TestCase):
    def test_template_is_valid(self):
        contract = pc.template("demo", (24.0, 32.0))
        self.assertEqual(pc.validate_contract(contract)["case_id"], "demo")

    def test_missing_predictions_is_rejected(self):
        contract = pc.template("demo", (24.0, 32.0))
        contract["predictions"] = {}
        with self.assertRaises(pc.PhysicsContractError):
            pc.validate_contract(contract)

    def test_bad_band_is_rejected(self):
        contract = pc.template("demo", (24.0, 32.0))
        contract["band_ghz"] = [32.0, 24.0]
        with self.assertRaises(pc.PhysicsContractError):
            pc.validate_contract(contract)

    def test_audit_consistent_and_contradiction(self):
        contract = pc.template("demo", (24.0, 32.0))
        contract["predictions"]["s11"]["expected_features"] = [
            {"kind": "resonance", "f_ghz": 28.0, "depth_db": -10.0,
             "tolerance_ghz": 0.5}
        ]
        consistent = pc.audit_s11(contract, [(27.0, -5.0), (28.0, -14.0), (29.0, -5.0)])
        self.assertEqual(consistent["status"], "CONSISTENT")
        contradiction = pc.audit_s11(contract, [(24.0, -1.0), (32.0, -1.0)])
        self.assertEqual(contradiction["status"], "CONTRADICTION")

    def test_cli_template_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "physics_contract.json"
            self.assertEqual(pc.cli_run(type("A", (), {
                "physics_command": "template", "case_id": "demo",
                "band": [24.0, 32.0], "out": out,
            })()), 0)
            self.assertTrue(out.is_file())
            self.assertEqual(pc.cli_run(type("A", (), {
                "physics_command": "validate", "contract": out,
            })()), 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["case_id"], "demo")


if __name__ == "__main__":
    unittest.main()
