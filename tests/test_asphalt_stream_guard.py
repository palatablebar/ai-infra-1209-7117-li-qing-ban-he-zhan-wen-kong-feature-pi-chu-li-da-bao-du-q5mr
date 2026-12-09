"""Unit tests for asphalt_stream_guard causal truncation and leakage sanitization."""

from __future__ import annotations

import unittest

from asphalt_mixer_feats.asphalt_stream_guard import (
    AsphaltStreamError,
    AsphaltStreamGuardService,
    parse_iso_utc_seconds,
)


class TestAsphaltStreamGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = AsphaltStreamGuardService()

    def test_future_events_truncated_at_decision_ts(self) -> None:
        records = [
            {
                "frame_id": "F-PAST",
                "mixer_id": "MIXER-A1",
                "silo_id": "SILO-N1",
                "event_ts": "2026-12-06T08:14:59Z",
                "sensors": {"discharge_temp_c": 165.0},
            },
            {
                "frame_id": "F-BOUNDARY",
                "mixer_id": "MIXER-A1",
                "silo_id": "SILO-N1",
                "event_ts": "2026-12-06T08:15:00Z",
                "sensors": {"discharge_temp_c": 165.5},
            },
            {
                "frame_id": "F-FUTURE",
                "mixer_id": "MIXER-A1",
                "silo_id": "SILO-N1",
                "event_ts": "2026-12-06T08:15:01Z",
                "sensors": {"discharge_temp_c": 167.2},
            },
        ]
        batch = self.guard.guard_stream(records, decision_ts="2026-12-06T08:15:00Z")
        accepted_ids = [f.frame_id for f in batch.accepted_frames]
        self.assertEqual(accepted_ids, ["F-PAST", "F-BOUNDARY"])
        self.assertEqual(batch.rejected_frame_ids, ("F-FUTURE",))
        self.assertTrue(any(d.code == "FUTURE_EVENT_TRUNCATED" for d in batch.diagnostics))

    def test_future_compaction_labels_stripped_without_affecting_historical_features(self) -> None:
        base_record = {
            "frame_id": "F-CLEAN",
            "mixer_id": "MIXER-A1",
            "silo_id": "SILO-N1",
            "event_ts": "2026-12-06T08:14:00Z",
            "sensors": {"discharge_temp_c": 164.8, "bitumen_ratio": 0.048},
        }
        polluted_record = {
            "frame_id": "F-CLEAN",
            "mixer_id": "MIXER-A1",
            "silo_id": "SILO-N1",
            "event_ts": "2026-12-06T08:14:00Z",
            "compaction_density": 0.991,
            "post_paving_voids": 3.4,
            "future_rut_depth_mm": 1.2,
            "sensors": {
                "discharge_temp_c": 164.8,
                "bitumen_ratio": 0.048,
                "future_window_temp_mean": 170.0,
            },
        }
        clean_out = self.guard.guard_stream([base_record], decision_ts="2026-12-06T08:15:00Z")
        polluted_out = self.guard.guard_stream([polluted_record], decision_ts="2026-12-06T08:15:00Z")
        self.assertEqual(clean_out.accepted_frames[0].sensors, polluted_out.accepted_frames[0].sensors)
        self.assertEqual(
            polluted_out.accepted_frames[0].stripped_future_fields,
            ("compaction_density", "future_rut_depth_mm", "future_window_temp_mean", "post_paving_voids"),
        )

    def test_strict_mode_rejects_frame_with_future_labels(self) -> None:
        record = {
            "frame_id": "F-LEAK",
            "mixer_id": "MIXER-B2",
            "silo_id": "SILO-S2",
            "event_ts": "2026-12-06T08:14:10Z",
            "compaction_density": 0.985,
            "sensors": {"discharge_temp_c": 165.0},
        }
        batch = self.guard.guard_stream([record], decision_ts="2026-12-06T08:15:00Z", strict_reject_future_labels=True)
        self.assertEqual(len(batch.accepted_frames), 0)
        self.assertEqual(batch.rejected_frame_ids, ("F-LEAK",))

    def test_timezone_offset_equivalence_with_utc_z(self) -> None:
        t_utc = parse_iso_utc_seconds("2026-12-06T08:15:00Z")
        t_plus8 = parse_iso_utc_seconds("2026-12-06T16:15:00+08:00")
        self.assertAlmostEqual(t_utc, t_plus8, places=6)

    def test_out_of_range_and_sentinel_signals_mapped_to_missing_channel(self) -> None:
        record = {
            "frame_id": "F-OOR",
            "mixer_id": "MIXER-A1",
            "silo_id": "SILO-N1",
            "event_ts": "2026-12-06T08:13:00Z",
            "sensors": {
                "discharge_temp_c": 410.0,
                "bitumen_ratio": "N/A",
                "mixer_current_a": 152.0,
            },
        }
        batch = self.guard.guard_stream([record], decision_ts="2026-12-06T08:15:00Z")
        frame = batch.accepted_frames[0]
        self.assertIsNone(frame.sensors["discharge_temp_c"])
        self.assertIsNone(frame.sensors["bitumen_ratio"])
        self.assertEqual(frame.sensors["mixer_current_a"], 152.0)
        self.assertEqual(frame.out_of_range_fields, ("discharge_temp_c",))
        self.assertEqual(frame.missing_fields, ("bitumen_ratio", "discharge_temp_c"))

    def test_duplicate_frame_id_retains_latest_causal_snapshot_deterministically(self) -> None:
        records = [
            {
                "frame_id": "F-DUP",
                "mixer_id": "MIXER-A1",
                "silo_id": "SILO-N1",
                "event_ts": "2026-12-06T08:12:00Z",
                "sensors": {"discharge_temp_c": 161.0},
            },
            {
                "frame_id": "F-DUP",
                "mixer_id": "MIXER-A1",
                "silo_id": "SILO-N1",
                "event_ts": "2026-12-06T08:14:00Z",
                "sensors": {"discharge_temp_c": 165.0},
            },
        ]
        batch = self.guard.guard_stream(records, decision_ts="2026-12-06T08:15:00Z")
        self.assertEqual(len(batch.accepted_frames), 1)
        self.assertEqual(batch.accepted_frames[0].sensors["discharge_temp_c"], 165.0)

    def test_invalid_unit_or_timestamp_raises_stream_error(self) -> None:
        with self.assertRaises(AsphaltStreamError):
            self.guard.guard_stream(
                [{"frame_id": "F-BAD", "mixer_id": "", "silo_id": "S1", "event_ts": "2026-12-06T08:00:00Z", "sensors": {}}],
                decision_ts="2026-12-06T08:15:00Z",
            )


if __name__ == "__main__":
    unittest.main()
