"""Unit tests for pyrometer_outage_mux 3-tier fallback and priority arbitration."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from asphalt_mixer_feats.pyrometer_outage_mux import (
    OutageMuxError,
    PyrometerOutageMuxService,
)


def _load_configs() -> tuple[dict, dict]:
    root = Path(__file__).resolve().parents[1]
    contract = json.loads((root / "configs" / "asphalt_feature_contract.json").read_text(encoding="utf-8"))
    seed = json.loads((root / "configs" / "mixer_baseline_seed.json").read_text(encoding="utf-8"))
    return contract, seed


class TestPyrometerOutageMux(unittest.TestCase):
    def setUp(self) -> None:
        self.contract, self.seed = _load_configs()
        self.mux = PyrometerOutageMuxService(self.contract, initial_config_hash="hash-v1", seed_baselines=self.seed)

    def test_priority_arbitration_is_strictly_order_independent(self) -> None:
        candidates_a = [
            {"source": "plant_global_default", "value": 164.5, "ts": "2026-12-06T08:00:00Z"},
            {"source": "unit_sliding_baseline", "value": 164.9, "ts": "2026-12-06T08:10:00Z"},
            {"source": "nearest_valid", "value": 166.3, "ts": "2026-12-06T08:14:30Z"},
        ]
        candidates_b = list(reversed(candidates_a))

        res_a = self.mux.resolve_channel(
            mixer_id="MIXER-A1",
            silo_id="SILO-NORTH-01",
            field="discharge_temp_c",
            decision_ts="2026-12-06T08:15:00Z",
            live_value=None,
            candidates=candidates_a,
        )
        res_b = self.mux.resolve_channel(
            mixer_id="MIXER-A1",
            silo_id="SILO-NORTH-01",
            field="discharge_temp_c",
            decision_ts="2026-12-06T08:15:00Z",
            live_value=None,
            candidates=candidates_b,
        )
        self.assertEqual(res_a.winning_source, "nearest_valid")
        self.assertEqual(res_a.resolved_value, 166.3)
        self.assertEqual(res_a.resolved_value, res_b.resolved_value)
        self.assertEqual(res_a.winning_source, res_b.winning_source)

    def test_stale_nearest_valid_falls_back_to_unit_sliding_baseline(self) -> None:
        # max_neighbor_lag_s is 45s; 180s lag must be rejected and fall back to unit_sliding_baseline.
        res = self.mux.resolve_channel(
            mixer_id="MIXER-B2",
            silo_id="SILO-SOUTH-02",
            field="discharge_temp_c",
            decision_ts="2026-12-06T08:15:00Z",
            live_value=None,
            candidates=[
                {"source": "nearest_valid", "value": 171.0, "ts": "2026-12-06T08:12:00Z"},
            ],
        )
        self.assertEqual(res.winning_source, "unit_sliding_baseline")
        self.assertEqual(res.tier_index, 2)
        self.assertTrue(any("NEIGHBOR_LAG_EXCEEDED" in item["reason"] for item in res.rejected_candidates))

    def test_future_candidate_timestamp_is_rejected(self) -> None:
        res = self.mux.resolve_channel(
            mixer_id="MIXER-C9",
            silo_id="SILO-UNKNOWN",
            field="discharge_temp_c",
            decision_ts="2026-12-06T08:15:00Z",
            live_value=None,
            candidates=[
                {"source": "nearest_valid", "value": 169.8, "ts": "2026-12-06T08:15:20Z"},
            ],
        )
        self.assertEqual(res.winning_source, "plant_global_default")
        self.assertEqual(res.resolved_value, 164.5)
        self.assertTrue(any(item["reason"] == "FUTURE_CANDIDATE_REJECTED" for item in res.rejected_candidates))

    def test_live_sensor_takes_precedence_over_all_fallback_tiers(self) -> None:
        res = self.mux.resolve_channel(
            mixer_id="MIXER-A1",
            silo_id="SILO-NORTH-01",
            field="discharge_temp_c",
            decision_ts="2026-12-06T08:15:00Z",
            live_value=163.8,
            candidates=[{"source": "nearest_valid", "value": 166.0, "ts": "2026-12-06T08:14:50Z"}],
        )
        self.assertEqual(res.winning_source, "live_sensor")
        self.assertEqual(res.resolved_value, 163.8)

    def test_resolve_frame_cache_invalidated_when_contract_defaults_update(self) -> None:
        sensors = {"discharge_temp_c": None, "bitumen_ratio": 0.048}
        first = self.mux.resolve_frame(
            mixer_id="MIXER-UNKNOWN",
            silo_id="SILO-UNKNOWN",
            decision_ts="2026-12-06T08:15:00Z",
            sensors=sensors,
        )
        second = self.mux.resolve_frame(
            mixer_id="MIXER-UNKNOWN",
            silo_id="SILO-UNKNOWN",
            decision_ts="2026-12-06T08:15:00Z",
            sensors=sensors,
        )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.resolved_sensors["discharge_temp_c"], 164.5)

        updated_contract = json.loads(json.dumps(self.contract))
        updated_contract["outage_policy"]["plant_defaults"]["discharge_temp_c"] = 169.2
        self.mux.invalidate_cache("hash-v2", updated_contract)
        third = self.mux.resolve_frame(
            mixer_id="MIXER-UNKNOWN",
            silo_id="SILO-UNKNOWN",
            decision_ts="2026-12-06T08:15:00Z",
            sensors=sensors,
        )
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v2")
        self.assertEqual(third.resolved_sensors["discharge_temp_c"], 169.2)

    def test_missing_default_field_raises_outage_mux_error(self) -> None:
        with self.assertRaises(OutageMuxError):
            self.mux.resolve_channel(
                mixer_id="MIXER-A1",
                silo_id="SILO-NORTH-01",
                field="nonexistent_channel",
                decision_ts="2026-12-06T08:15:00Z",
            )


if __name__ == "__main__":
    unittest.main()
