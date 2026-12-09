"""Contracts for offline PSI/JS distribution drift and imbalanced alert evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class DriftProbeError(ValueError):
    """Raised when drift evaluation distributions or label records are invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class FeatureDriftMetric:
    """PSI and Jensen-Shannon divergence report for one continuous feature channel."""

    feature_name: str
    baseline_count: int
    current_count: int
    bucket_count: int
    is_zero_variance: bool
    psi: float
    js_divergence: float
    drift_status: str
    baseline_probs: tuple[float, ...]
    current_probs: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_name": self.feature_name,
            "baseline_count": self.baseline_count,
            "current_count": self.current_count,
            "bucket_count": self.bucket_count,
            "is_zero_variance": self.is_zero_variance,
            "psi": self.psi,
            "js_divergence": self.js_divergence,
            "drift_status": self.drift_status,
            "baseline_probs": list(self.baseline_probs),
            "current_probs": list(self.current_probs),
        }


@dataclass(frozen=True)
class AlertMetricsReport:
    """Precision/Recall/F1/ECE metrics with explicit empty-positive-set protection."""

    total_samples: int
    positive_count: int
    predicted_positive_count: int
    tp: int
    fp: int
    tn: int
    fn: int
    empty_positive_set: bool
    precision: float | None
    recall: float | None
    f1: float | None
    accuracy: float
    ece: float
    precision_status: str
    recall_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_samples": self.total_samples,
            "positive_count": self.positive_count,
            "predicted_positive_count": self.predicted_positive_count,
            "tp": self.tp,
            "fp": self.fp,
            "tn": self.tn,
            "fn": self.fn,
            "empty_positive_set": self.empty_positive_set,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "accuracy": self.accuracy,
            "ece": self.ece,
            "precision_status": self.precision_status,
            "recall_status": self.recall_status,
        }


@dataclass(frozen=True)
class DriftProbeReport:
    """Combined feature drift and outage-alert quality evaluation report."""

    feature_drifts: dict[str, FeatureDriftMetric]
    alert_metrics: AlertMetricsReport
    overall_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "feature_drifts": {k: v.to_dict() for k, v in self.feature_drifts.items()},
            "alert_metrics": self.alert_metrics.to_dict(),
        }
