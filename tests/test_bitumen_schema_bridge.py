"""Unit tests for bitumen_schema_bridge cross-generation conversion and DAG validation."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from asphalt_mixer_feats.bitumen_schema_bridge import (
    BitumenSchemaBridgeService,
    CyclicFeatureGraphError,
    SchemaBridgeError,
)


def _load_seed_contract() -> dict:
    root = Path(__file__).resolve().parents[1]
    return json.loads((root / "configs" / "asphalt_feature_contract.json").read_text(encoding="utf-8"))


class TestBitumenSchemaBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.contract = _load_seed_contract()
        self.bridge = BitumenSchemaBridgeService(self.contract, initial_config_hash="hash-v1")

    def test_bridges_v1_binned_schema_to_v3_continuous_features(self) -> None:
        res = self.bridge.bridge_frame(
            "V1-FRAME",
            {
                "fines_band": "F_OPT",
                "mid_band": "M_OPT",
                "coarse_band": "C_OPT",
                "bitumen_band": "B_OPT",
                "temp_tier": "T_OPT",
                "current_band": "I_NOMINAL",
            },
            schema_generation="v1",
        )
        self.assertEqual(res.base_features["discharge_temp_c"], 165.0)
        self.assertEqual(res.base_features["bitumen_ratio"], 0.048)
        self.assertIn("mix_stability_score", res.derived_features)
        self.assertGreater(res.derived_features["thermal_margin_c"], 0.99)

    def test_bridges_v2_percentage_bitumen_and_aliases_to_v3(self) -> None:
        res = self.bridge.bridge_frame(
            "V2-FRAME",
            {
                "agg_0075": 6.0,
                "agg_236": 32.0,
                "agg_475": 53.0,
                "asphalt_pct": 4.95,
                "ir_temp_c": 166.5,
                "pot_amp": 152.0,
            },
            schema_generation="v2",
        )
        self.assertAlmostEqual(res.base_features["bitumen_ratio"], 0.0495, places=6)
        self.assertEqual(res.base_features["discharge_temp_c"], 166.5)
        self.assertIn("v2_unit_scale:asphalt_pct->bitumen_ratio", res.bridge_notes)

    def test_rejects_cyclic_feature_dependency_with_explicit_cycle_path(self) -> None:
        cyclic_nodes = [
            {"name": "alpha_feat", "deps": ["beta_feat"], "formula": "identity"},
            {"name": "beta_feat", "deps": ["gamma_feat"], "formula": "identity"},
            {"name": "gamma_feat", "deps": ["alpha_feat"], "formula": "identity"},
        ]
        with self.assertRaises(CyclicFeatureGraphError) as ctx:
            self.bridge.validate_and_compile_dag(cyclic_nodes)
        self.assertEqual(ctx.exception.code, "CYCLIC_FEATURE_DEPENDENCY")
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 3)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_rejects_self_referential_dag_node(self) -> None:
        self_loop = [{"name": "thermal_margin_c", "deps": ["thermal_margin_c"], "formula": "thermal_margin"}]
        with self.assertRaises(CyclicFeatureGraphError) as ctx:
            self.bridge.validate_and_compile_dag(self_loop)
        self.assertEqual(ctx.exception.cycle_path, ("thermal_margin_c", "thermal_margin_c"))

    def test_topological_order_places_dependencies_before_consumers(self) -> None:
        plan = self.bridge.validate_and_compile_dag()
        order = plan.topo_order
        self.assertLess(order.index("discharge_temp_c"), order.index("thermal_margin_c"))
        self.assertLess(order.index("viscosity_proxy"), order.index("coating_energy_index"))
        self.assertLess(order.index("coating_energy_index"), order.index("mix_stability_score"))

    def test_config_hash_cache_hits_and_invalidates_on_contract_change(self) -> None:
        sensors = {
            "fines_0075_pct": 5.8,
            "mid_236_pct": 31.5,
            "coarse_475_pct": 54.2,
            "bitumen_ratio": 0.048,
            "discharge_temp_c": 165.0,
            "mixer_current_a": 148.0,
        }
        first = self.bridge.bridge_frame("F-CACHE", sensors, schema_generation="v3")
        second = self.bridge.bridge_frame("F-CACHE", sensors, schema_generation="v3")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        updated_contract = json.loads(json.dumps(self.contract))
        updated_contract["temp_bounds_c"]["target"] = 172.0
        self.bridge.invalidate_cache("hash-v2", updated_contract)
        third = self.bridge.bridge_frame("F-CACHE", sensors, schema_generation="v3")
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v2")
        self.assertNotAlmostEqual(
            first.derived_features["thermal_margin_c"],
            third.derived_features["thermal_margin_c"],
            places=3,
        )

    def test_unknown_v1_bin_code_raises_schema_bridge_error(self) -> None:
        with self.assertRaises(SchemaBridgeError):
            self.bridge.bridge_frame("V1-BAD", {"temp_tier": "T_UNKNOWN"}, schema_generation="v1")


if __name__ == "__main__":
    unittest.main()
