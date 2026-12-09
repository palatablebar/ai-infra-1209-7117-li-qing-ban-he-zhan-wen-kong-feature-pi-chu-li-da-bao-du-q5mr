"""Unit tests for aggregate_welford_stat online reduction and numerical stability."""

from __future__ import annotations

import math
import unittest

from asphalt_mixer_feats.aggregate_welford_stat import (
    AggregateWelfordStatService,
    WelfordChannelError,
    decimal_reference_stats,
    merge_welford_states,
    welford_reduce,
)


class TestAggregateWelfordStat(unittest.TestCase):
    def setUp(self) -> None:
        self.service = AggregateWelfordStatService()

    def test_large_constant_offset_prevents_catastrophic_cancellation(self) -> None:
        # Naive E[x^2] - E[x]^2 under float64 loses precision or goes negative around large offsets.
        series = [1e8 + 0.001, 1e8 + 0.004, 1e8 + 0.002, 1e8 + 0.005, 1e8 + 0.003]
        summary = self.service.summarize_channel("sieve_1e8", series)
        dec_mean, dec_var, dec_std = decimal_reference_stats(series)

        self.assertGreater(summary.population_variance, 0.0)
        self.assertAlmostEqual(summary.mean, dec_mean, places=6)
        self.assertAlmostEqual(summary.population_variance, dec_var, places=10)
        self.assertAlmostEqual(summary.population_std, dec_std, places=8)
        self.assertTrue(all(math.isfinite(z) for z in summary.standardized_values))

    def test_constant_zero_variance_channel_returns_zero_without_div_zero(self) -> None:
        constant_series = [100000.0, 100000.0, 100000.0, 100000.0]
        summary = self.service.summarize_channel("const_hopper", constant_series)
        self.assertTrue(summary.is_constant_channel)
        self.assertEqual(summary.population_variance, 0.0)
        self.assertEqual(summary.population_std, 0.0)
        self.assertEqual(summary.stability_band, "CONSTANT")
        self.assertEqual(summary.standardized_values, (0.0, 0.0, 0.0, 0.0))

    def test_chan_parallel_merge_matches_single_pass_welford(self) -> None:
        full_series = [100000.2, 100001.5, 99999.8, 100002.1, 100000.9, 100001.3, 99998.7]
        left = welford_reduce(full_series[:3])
        right = welford_reduce(full_series[3:])
        merged = merge_welford_states(left, right)
        whole = welford_reduce(full_series)

        self.assertEqual(merged.count, whole.count)
        self.assertAlmostEqual(merged.mean, whole.mean, places=10)
        self.assertAlmostEqual(merged.m2, whole.m2, places=10)

    def test_single_element_channel_handled_without_sample_var_crash(self) -> None:
        summary = self.service.summarize_channel("single_drop", [54.2])
        self.assertEqual(summary.count, 1)
        self.assertTrue(summary.is_constant_channel)
        self.assertEqual(summary.sample_variance, 0.0)
        self.assertEqual(summary.standardized_values, (0.0,))

    def test_standardized_values_have_zero_mean_for_non_constant_channel(self) -> None:
        series = [5.2, 5.8, 6.4, 5.6, 6.0, 5.5]
        summary = self.service.summarize_channel("fines_0075_pct", series)
        self.assertFalse(summary.is_constant_channel)
        self.assertAlmostEqual(sum(summary.standardized_values), 0.0, places=9)

    def test_rejects_empty_or_non_finite_series(self) -> None:
        with self.assertRaises(WelfordChannelError):
            self.service.summarize_channel("empty", [])
        with self.assertRaises(WelfordChannelError):
            self.service.summarize_channel("nan_ch", [1.0, float("nan")])


if __name__ == "__main__":
    unittest.main()
