"""Offline PSI/JS distribution drift calculation and empty-positive-safe alert evaluation."""

from __future__ import annotations

import bisect
import math
from typing import Any, Mapping, Sequence

from .contracts import (
    AlertMetricsReport,
    DriftProbeError,
    DriftProbeReport,
    FeatureDriftMetric,
)


def _validate_numeric_list(values: Sequence[float | int], label: str) -> list[float]:
    if not isinstance(values, (list, tuple)) or not values:
        raise DriftProbeError("EMPTY_DISTRIBUTION", f"'{label}' must be a non-empty numeric sequence")
    out: list[float] = []
    for idx, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise DriftProbeError("NON_NUMERIC_VALUE", f"'{label}[{idx}]' is not numeric: {item!r}")
        num = float(item)
        if not math.isfinite(num):
            raise DriftProbeError("NON_FINITE_VALUE", f"'{label}[{idx}]' is non-finite")
        out.append(num)
    return out


def _histogram_probs(values: Sequence[float], edges: Sequence[float], eps: float) -> tuple[float, ...]:
    bucket_count = len(edges) - 1
    counts = [0] * bucket_count
    interior_edges = list(edges[1:-1])
    for val in values:
        idx = bisect.bisect_right(interior_edges, val)
        if idx < 0:
            idx = 0
        elif idx >= bucket_count:
            idx = bucket_count - 1
        counts[idx] += 1

    total = float(len(values))
    smoothed = [(c / total) + eps for c in counts]
    denom = sum(smoothed)
    return tuple(p / denom for p in smoothed)


class AsphaltDriftProbeService:
    """Computes PSI/JS drift and Precision/Recall while isolating zero-variance and empty-positive cases."""

    def __init__(
        self,
        *,
        psi_warn: float = 0.1,
        psi_alert: float = 0.25,
        js_alert: float = 0.12,
        min_bucket_eps: float = 1e-6,
        ece_bins: int = 5,
    ) -> None:
        if min_bucket_eps <= 0.0:
            raise DriftProbeError("INVALID_EPS", "min_bucket_eps must be positive")
        self._psi_warn = float(psi_warn)
        self._psi_alert = float(psi_alert)
        self._js_alert = float(js_alert)
        self._eps = float(min_bucket_eps)
        self._ece_bins = max(2, int(ece_bins))

    def compute_feature_drift(
        self,
        feature_name: str,
        baseline_values: Sequence[float | int],
        current_values: Sequence[float | int],
        edges: Sequence[float | int] | None = None,
    ) -> FeatureDriftMetric:
        """Compute PSI and JS divergence with explicit zero-variance bucket protection."""
        base = _validate_numeric_list(baseline_values, f"{feature_name}.baseline_values")
        curr = _validate_numeric_list(current_values, f"{feature_name}.current_values")

        base_min, base_max = min(base), max(base)
        curr_min, curr_max = min(curr), max(curr)
        is_zero_var = (base_max == base_min) and (curr_max == curr_min)

        if edges is not None:
            clean_edges = [float(e) for e in edges]
            if len(clean_edges) < 2 or any(clean_edges[i] >= clean_edges[i + 1] for i in range(len(clean_edges) - 1)):
                raise DriftProbeError("INVALID_BUCKET_EDGES", f"Invalid edges for '{feature_name}'")
        elif is_zero_var:
            center = base_min
            clean_edges = [center - 1.0, center + 1.0]
        else:
            lo = min(base_min, curr_min)
            hi = max(base_max, curr_max)
            if hi == lo:
                clean_edges = [lo - 1.0, hi + 1.0]
            else:
                step = (hi - lo) / 5.0
                clean_edges = [lo + i * step for i in range(6)]

        # If all baseline values are identical and all current values equal that same constant,
        # short-circuit with conserved single-bucket probability after verifying edge validity.
        if is_zero_var and base_min == curr_min:
            b_probs = _histogram_probs(base, clean_edges, self._eps)
            c_probs = _histogram_probs(curr, clean_edges, self._eps)
            return FeatureDriftMetric(
                feature_name=feature_name,
                baseline_count=len(base),
                current_count=len(curr),
                bucket_count=len(clean_edges) - 1,
                is_zero_variance=True,
                psi=0.0,
                js_divergence=0.0,
                drift_status="ZERO_VARIANCE_STABLE",
                baseline_probs=tuple(round(p, 8) for p in b_probs),
                current_probs=tuple(round(p, 8) for p in c_probs),
            )

        b_probs = _histogram_probs(base, clean_edges, self._eps)
        c_probs = _histogram_probs(curr, clean_edges, self._eps)

        psi = 0.0
        js_div = 0.0
        log2 = math.log(2.0)
        for p_b, p_c in zip(b_probs, c_probs):
            psi += (p_c - p_b) * math.log(p_c / p_b)
            m = 0.5 * (p_b + p_c)
            js_div += 0.5 * (p_b * math.log(p_b / m) / log2 + p_c * math.log(p_c / m) / log2)

        psi = round(max(0.0, psi), 6)
        js_div = round(max(0.0, min(1.0, js_div)), 6)

        if is_zero_var:
            status = "ZERO_VARIANCE_SHIFT"
        elif psi >= self._psi_alert or js_div >= self._js_alert:
            status = "DRIFT_ALERT"
        elif psi >= self._psi_warn:
            status = "DRIFT_WARN"
        else:
            status = "STABLE"

        return FeatureDriftMetric(
            feature_name=feature_name,
            baseline_count=len(base),
            current_count=len(curr),
            bucket_count=len(clean_edges) - 1,
            is_zero_variance=is_zero_var,
            psi=psi,
            js_divergence=js_div,
            drift_status=status,
            baseline_probs=tuple(round(p, 8) for p in b_probs),
            current_probs=tuple(round(p, 8) for p in c_probs),
        )

    def evaluate_alert_predictions(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        default_threshold: float = 0.5,
    ) -> AlertMetricsReport:
        """Evaluate Precision, Recall, F1, and ECE without 0/0 crashes on empty positive sets."""
        if not isinstance(records, (list, tuple)) or not records:
            raise DriftProbeError("EMPTY_ALERT_RECORDS", "alert_predictions must be a non-empty sequence")

        tp = fp = tn = fn = 0
        bin_counts = [0] * self._ece_bins
        bin_conf_sums = [0.0] * self._ece_bins
        bin_acc_sums = [0.0] * self._ece_bins

        for idx, rec in enumerate(records):
            if not isinstance(rec, Mapping):
                raise DriftProbeError("INVALID_ALERT_RECORD", f"Record {idx} must be a mapping")
            y_true_raw = rec.get("y_true")
            y_prob_raw = rec.get("y_prob")
            thresh_raw = rec.get("threshold", default_threshold)
            if y_true_raw not in (0, 1, False, True):
                raise DriftProbeError("INVALID_LABEL", f"Record {idx} y_true must be 0 or 1")
            if isinstance(y_prob_raw, bool) or not isinstance(y_prob_raw, (int, float)):
                raise DriftProbeError("INVALID_PROBABILITY", f"Record {idx} y_prob must be numeric")
            prob = float(y_prob_raw)
            if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
                raise DriftProbeError("OUT_OF_RANGE_PROBABILITY", f"Record {idx} y_prob={prob} outside [0, 1]")

            y_true = int(bool(y_true_raw))
            y_pred = 1 if prob >= float(thresh_raw) else 0
            if y_true == 1 and y_pred == 1:
                tp += 1
            elif y_true == 0 and y_pred == 1:
                fp += 1
            elif y_true == 0 and y_pred == 0:
                tn += 1
            else:
                fn += 1

            bin_idx = min(self._ece_bins - 1, int(prob * self._ece_bins))
            bin_counts[bin_idx] += 1
            bin_conf_sums[bin_idx] += prob
            bin_acc_sums[bin_idx] += float(y_true)

        total = len(records)
        pos_count = tp + fn
        pred_pos_count = tp + fp
        empty_pos = pos_count == 0

        if pred_pos_count == 0:
            precision: float | None = None
            precision_status = "NO_POSITIVE_PREDICTIONS"
        else:
            precision = round(tp / pred_pos_count, 6)
            precision_status = "OK"

        if empty_pos:
            recall: float | None = None
            recall_status = "EMPTY_POSITIVE_SET"
        else:
            recall = round(tp / pos_count, 6)
            recall_status = "OK"

        if precision is not None and recall is not None and (precision + recall) > 0.0:
            f1: float | None = round(2.0 * precision * recall / (precision + recall), 6)
        elif precision is not None and recall is not None:
            f1 = 0.0
        else:
            f1 = None

        accuracy = round((tp + tn) / total, 6)
        ece = 0.0
        for b_cnt, c_sum, a_sum in zip(bin_counts, bin_conf_sums, bin_acc_sums):
            if b_cnt > 0:
                ece += (b_cnt / total) * abs((a_sum / b_cnt) - (c_sum / b_cnt))
        ece = round(ece, 6)

        return AlertMetricsReport(
            total_samples=total,
            positive_count=pos_count,
            predicted_positive_count=pred_pos_count,
            tp=tp,
            fp=fp,
            tn=tn,
            fn=fn,
            empty_positive_set=empty_pos,
            precision=precision,
            recall=recall,
            f1=f1,
            accuracy=accuracy,
            ece=ece,
            precision_status=precision_status,
            recall_status=recall_status,
        )

    def probe_dataset(self, payload: Mapping[str, Any]) -> DriftProbeReport:
        """Evaluate both feature distributions and outage-alert labels from an evaluation payload."""
        if not isinstance(payload, Mapping):
            raise DriftProbeError("INVALID_PAYLOAD", "Evaluation payload must be a mapping")
        dist_map = payload.get("feature_distributions")
        if not isinstance(dist_map, Mapping) or not dist_map:
            raise DriftProbeError("MISSING_DISTRIBUTIONS", "feature_distributions must be a non-empty mapping")

        feature_drifts: dict[str, FeatureDriftMetric] = {}
        for feat_name in sorted(dist_map):
            spec = dist_map[feat_name]
            if not isinstance(spec, Mapping):
                raise DriftProbeError("INVALID_DISTRIBUTION_SPEC", f"Spec for '{feat_name}' must be a mapping")
            feature_drifts[feat_name] = self.compute_feature_drift(
                feat_name,
                spec.get("baseline_values", ()),
                spec.get("current_values", ()),
                edges=spec.get("edges"),
            )

        alert_records = payload.get("alert_predictions")
        if alert_records is None:
            alert_records = payload.get("empty_positive_bucket")
        if alert_records is None:
            raise DriftProbeError("MISSING_ALERT_PREDICTIONS", "alert_predictions is required")

        alert_metrics = self.evaluate_alert_predictions(alert_records)

        statuses = {m.drift_status for m in feature_drifts.values()}
        if "DRIFT_ALERT" in statuses or "ZERO_VARIANCE_SHIFT" in statuses:
            overall = "DRIFT_ALERT"
        elif "DRIFT_WARN" in statuses:
            overall = "DRIFT_WARN"
        elif alert_metrics.empty_positive_set:
            overall = "STABLE_WITH_EMPTY_POSITIVE_SET"
        else:
            overall = "STABLE"

        return DriftProbeReport(
            feature_drifts=feature_drifts,
            alert_metrics=alert_metrics,
            overall_status=overall,
        )
