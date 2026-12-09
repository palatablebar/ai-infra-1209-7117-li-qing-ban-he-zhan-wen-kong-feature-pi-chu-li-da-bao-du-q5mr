"""Unit tests for asphalt_drift_probe PSI/JS drift and imbalanced alert evaluation."""

from __future__ import annotations

import math
import unittest

from asphalt_mixer_feats.asphalt_drift_probe import (
    AsphaltDriftProbeService,
    DriftProbeError,
)


class TestAsphaltDriftProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = AsphaltDriftProbeService()

    def test_identical_distributions_yield_near_zero_psi_and_js(self) -> None:
        vals = [160.0, 162.0, 164.0, 165.0, 166.0, 168.0, 170.0]
        metric = self.probe.compute_feature_drift(
            "discharge_temp_c",
            vals,
            list(reversed(vals)),
            edges=[155.0, 162.0, 166.0, 175.0],
        )
        self.assertAlmostEqual(metric.psi, 0.0, places=6)
        self.assertAlmostEqual(metric.js_divergence, 0.0, places=6)
        self.assertEqual(metric.drift_status, "STABLE")

    def test_zero_variance_constant_buckets_handled_without_division_by_zero(self) -> None:
        const_vals = [5.8, 5.8, 5.8, 5.8, 5.8]
        metric = self.probe.compute_feature_drift(
            "constant_sieve",
            const_vals,
            const_vals,
            edges=[5.0, 5.5, 6.0, 6.5],
        )
        self.assertTrue(metric.is_zero_variance)
        self.assertEqual(metric.psi, 0.0)
        self.assertEqual(metric.js_divergence, 0.0)
        self.assertEqual(metric.drift_status, "ZERO_VARIANCE_STABLE")
        self.assertAlmostEqual(sum(metric.baseline_probs), 1.0, places=6)

    def test_shifted_distribution_triggers_drift_alert_and_is_permutation_invariant(self) -> None:
        base = [161.0, 162.5, 164.0, 165.0, 165.5, 166.0, 167.0, 168.0]
        curr = [142.0, 145.0, 146.5, 148.0, 180.0, 183.0, 185.0, 188.0]
        edges = [140.0, 155.0, 162.0, 168.0, 175.0, 195.0]
        m1 = self.probe.compute_feature_drift("discharge_temp_c", base, curr, edges=edges)
        m2 = self.probe.compute_feature_drift("discharge_temp_c", list(reversed(base)), list(reversed(curr)), edges=edges)
        self.assertEqual(m1.drift_status, "DRIFT_ALERT")
        self.assertGreater(m1.psi, 0.25)
        self.assertTrue(math.isfinite(m1.js_divergence))
        self.assertAlmostEqual(m1.psi, m2.psi, places=6)
        self.assertAlmostEqual(m1.js_divergence, m2.js_divergence, places=6)

    def test_empty_positive_label_set_returns_explicit_none_recall_not_crash_or_one(self) -> None:
        all_negative = [
            {"sample_id": "N1", "y_true": 0, "y_prob": 0.15, "threshold": 0.5},
            {"sample_id": "N2", "y_true": 0, "y_prob": 0.30, "threshold": 0.5},
            {"sample_id": "N3", "y_true": 0, "y_prob": 0.72, "threshold": 0.5},
        ]
        report = self.probe.evaluate_alert_predictions(all_negative)
        self.assertTrue(report.empty_positive_set)
        self.assertEqual(report.positive_count, 0)
        self.assertIsNone(report.recall)
        self.assertIsNone(report.f1)
        self.assertEqual(report.recall_status, "EMPTY_POSITIVE_SET")
        self.assertEqual(report.precision, 0.0)

    def test_no_positive_predictions_reports_explicit_precision_status(self) -> None:
        missed_pos = [
            {"sample_id": "P1", "y_true": 1, "y_prob": 0.2, "threshold": 0.5},
            {"sample_id": "N1", "y_true": 0, "y_prob": 0.1, "threshold": 0.5},
        ]
        report = self.probe.evaluate_alert_predictions(missed_pos)
        self.assertFalse(report.empty_positive_set)
        self.assertIsNone(report.precision)
        self.assertEqual(report.precision_status, "NO_POSITIVE_PREDICTIONS")
        self.assertEqual(report.recall, 0.0)

    def test_alert_metrics_are_invariant_under_sample_permutation(self) -> None:
        records = [
            {"sample_id": "1", "y_true": 1, "y_prob": 0.88, "threshold": 0.5},
            {"sample_id": "2", "y_true": 1, "y_prob": 0.40, "threshold": 0.5},
            {"sample_id": "3", "y_true": 0, "y_prob": 0.65, "threshold": 0.5},
            {"sample_id": "4", "y_true": 0, "y_prob": 0.10, "threshold": 0.5},
        ]
        r1 = self.probe.evaluate_alert_predictions(records)
        r2 = self.probe.evaluate_alert_predictions(list(reversed(records)))
        self.assertEqual(r1.precision, r2.precision)
        self.assertEqual(r1.recall, r2.recall)
        self.assertEqual(r1.ece, r2.ece)

    def test_invalid_probability_raises_drift_probe_error(self) -> None:
        with self.assertRaises(DriftProbeError):
            self.probe.evaluate_alert_predictions([{"y_true": 1, "y_prob": 1.4}])


if __name__ == "__main__":
    unittest.main()
