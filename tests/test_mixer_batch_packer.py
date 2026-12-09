"""Unit tests for mixer_batch_packer sequence isolation and batch invariance."""

from __future__ import annotations

import unittest

from asphalt_mixer_feats.mixer_batch_packer import (
    BatchPackError,
    MixerBatchPackerService,
)


class TestMixerBatchPacker(unittest.TestCase):
    def setUp(self) -> None:
        self.packer = MixerBatchPackerService(ema_alpha=0.4, nominal_current_a=148.0)

    def test_batch_one_vs_mixed_length_padded_batch_invariance_within_1e6(self) -> None:
        short_sample = {
            "sample_id": "SHORT-1",
            "mixer_id": "MIXER-A1",
            "steps": [
                {"discharge_temp_c": 164.0, "bitumen_ratio": 0.048, "mixer_current_a": 146.0, "fines_0075_pct": 5.7},
                {"discharge_temp_c": 165.6, "bitumen_ratio": 0.049, "mixer_current_a": 152.0, "fines_0075_pct": 6.1},
            ],
        }
        long_sample = {
            "sample_id": "LONG-6",
            "mixer_id": "MIXER-B2",
            "steps": [
                {"discharge_temp_c": 160.0 + i, "bitumen_ratio": 0.047 + 0.001 * i, "mixer_current_a": 140.0 + 3 * i, "fines_0075_pct": 5.5 + 0.1 * i}
                for i in range(6)
            ],
        }
        max_err = self.packer.max_batch_invariance_error([short_sample, long_sample])
        self.assertLess(max_err, 1e-6)

    def test_explicit_invalid_masked_sentinel_slots_are_isolated(self) -> None:
        clean = {
            "sample_id": "S-CLEAN",
            "mixer_id": "MIXER-A1",
            "steps": [
                {"discharge_temp_c": 165.0, "bitumen_ratio": 0.048, "mixer_current_a": 148.0, "fines_0075_pct": 5.8, "valid_mask": True},
            ],
        }
        with_masked_noise = {
            "sample_id": "S-CLEAN",
            "mixer_id": "MIXER-A1",
            "steps": [
                {"discharge_temp_c": 165.0, "bitumen_ratio": 0.048, "mixer_current_a": 148.0, "fines_0075_pct": 5.8, "valid_mask": True},
                {"discharge_temp_c": float("nan"), "bitumen_ratio": 99.0, "mixer_current_a": 99999.0, "fines_0075_pct": 99.0, "valid_mask": False},
            ],
        }
        out_clean = self.packer.pack_single(clean)
        out_masked = self.packer.pack_single(with_masked_noise)
        self.assertEqual(out_clean.feature_vector, out_masked.feature_vector)
        self.assertEqual(out_masked.valid_steps, 1)
        self.assertEqual(out_masked.padded_steps, 1)

    def test_all_masked_sequence_returns_deterministic_zeros_without_nan(self) -> None:
        all_masked = {
            "sample_id": "S-MASKED",
            "mixer_id": "MIXER-A1",
            "steps": [
                {"discharge_temp_c": 170.0, "bitumen_ratio": 0.05, "mixer_current_a": 160.0, "fines_0075_pct": 6.0, "valid_mask": False},
                {"discharge_temp_c": 171.0, "bitumen_ratio": 0.05, "mixer_current_a": 162.0, "fines_0075_pct": 6.2, "valid_mask": False},
            ],
        }
        res = self.packer.pack_single(all_masked)
        self.assertTrue(res.all_masked)
        self.assertEqual(res.valid_steps, 0)
        self.assertEqual(res.feature_vector, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

    def test_padded_masks_shape_matches_max_seq_len(self) -> None:
        s1 = {"sample_id": "A", "mixer_id": "M1", "steps": [{"discharge_temp_c": 164.0, "bitumen_ratio": 0.048, "mixer_current_a": 148.0, "fines_0075_pct": 5.8}]}
        s2 = {"sample_id": "B", "mixer_id": "M2", "steps": [
            {"discharge_temp_c": 164.0, "bitumen_ratio": 0.048, "mixer_current_a": 148.0, "fines_0075_pct": 5.8},
            {"discharge_temp_c": 166.0, "bitumen_ratio": 0.049, "mixer_current_a": 150.0, "fines_0075_pct": 6.0},
            {"discharge_temp_c": 167.0, "bitumen_ratio": 0.050, "mixer_current_a": 152.0, "fines_0075_pct": 6.1},
        ]}
        batch = self.packer.pack_batch([s1, s2])
        self.assertEqual(batch.max_seq_len, 3)
        self.assertEqual(batch.padded_masks[0], (True, False, False))
        self.assertEqual(batch.padded_masks[1], (True, True, True))

    def test_changing_peer_row_in_batch_does_not_alter_target_sample_vector(self) -> None:
        target = {
            "sample_id": "TARGET",
            "mixer_id": "MIXER-A1",
            "steps": [
                {"discharge_temp_c": 163.0, "bitumen_ratio": 0.047, "mixer_current_a": 144.0, "fines_0075_pct": 5.5},
                {"discharge_temp_c": 165.0, "bitumen_ratio": 0.048, "mixer_current_a": 149.0, "fines_0075_pct": 5.9},
            ],
        }
        peer_a = {"sample_id": "PEER", "mixer_id": "M2", "steps": [{"discharge_temp_c": 140.0, "bitumen_ratio": 0.04, "mixer_current_a": 100.0, "fines_0075_pct": 4.0}]}
        peer_b = {"sample_id": "PEER", "mixer_id": "M2", "steps": [
            {"discharge_temp_c": 195.0, "bitumen_ratio": 0.065, "mixer_current_a": 300.0, "fines_0075_pct": 9.0}
            for _ in range(5)
        ]}
        res_a = self.packer.pack_batch([target, peer_a]).samples[0]
        res_b = self.packer.pack_batch([target, peer_b]).samples[0]
        self.assertEqual(res_a.feature_vector, res_b.feature_vector)

    def test_empty_batch_raises_batch_pack_error(self) -> None:
        with self.assertRaises(BatchPackError):
            self.packer.pack_batch([])


if __name__ == "__main__":
    unittest.main()
