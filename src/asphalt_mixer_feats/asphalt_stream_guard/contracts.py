"""Data contracts and physical limits for causal asphalt telemetry stream guarding."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

FUTURE_LABEL_FIELDS: frozenset[str] = frozenset(
    {
        "compaction_density",
        "post_paving_voids",
        "core_sample_grade",
        "marshall_stability_kn",
        "future_window_temp_mean",
        "future_window_bitumen_mean",
        "future_rut_depth_mm",
        "lane_audit_label",
    }
)

SENSOR_PHYSICAL_LIMITS: dict[str, tuple[float, float]] = {
    "fines_0075_pct": (0.0, 25.0),
    "mid_236_pct": (0.0, 75.0),
    "coarse_475_pct": (0.0, 95.0),
    "bitumen_ratio": (0.01, 0.12),
    "discharge_temp_c": (60.0, 260.0),
    "mixer_current_a": (0.0, 650.0),
}

ALIAS_FIELD_GROUPS: dict[str, tuple[str, ...]] = {
    "fines_0075_pct": ("fines_0075_pct", "agg_0075", "fines_pct", "fines_band"),
    "mid_236_pct": ("mid_236_pct", "agg_236", "mid_pct", "mid_band"),
    "coarse_475_pct": ("coarse_475_pct", "agg_475", "coarse_pct", "coarse_band"),
    "bitumen_ratio": ("bitumen_ratio", "asphalt_pct", "bitumen_band"),
    "discharge_temp_c": ("discharge_temp_c", "ir_temp_c", "pyrometer_c", "temp_tier"),
    "mixer_current_a": ("mixer_current_a", "pot_amp", "current_a", "current_band"),
}


class AsphaltStreamError(ValueError):
    """Raised when telemetry stream structure or decision timestamp is invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class DiagnosticIssue:
    """Structured diagnostic event emitted during stream sanitization."""

    frame_id: str
    code: str
    detail: str
    severity: str = "warn"

    def to_dict(self) -> dict[str, str]:
        return {
            "frame_id": self.frame_id,
            "code": self.code,
            "detail": self.detail,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class RawTelemetryRecord:
    """Validated input telemetry payload prior to causal truncation."""

    frame_id: str
    mixer_id: str
    silo_id: str
    event_ts: str
    decision_ts: str
    schema_generation: str
    sensors: Mapping[str, Any]
    sieve_series_g: tuple[float, ...] = ()
    extra_fields: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardedTelemetryFrame:
    """Point-in-time safe telemetry frame stripped of any future-leaked fields."""

    frame_id: str
    mixer_id: str
    silo_id: str
    event_ts: str
    event_epoch_s: float
    decision_ts: str
    decision_epoch_s: float
    schema_generation: str
    sensors: dict[str, Any]
    sieve_series_g: tuple[float, ...]
    stripped_future_fields: tuple[str, ...]
    out_of_range_fields: tuple[str, ...]
    missing_fields: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "mixer_id": self.mixer_id,
            "silo_id": self.silo_id,
            "event_ts": self.event_ts,
            "event_epoch_s": self.event_epoch_s,
            "decision_ts": self.decision_ts,
            "decision_epoch_s": self.decision_epoch_s,
            "schema_generation": self.schema_generation,
            "sensors": dict(self.sensors),
            "sieve_series_g": list(self.sieve_series_g),
            "stripped_future_fields": list(self.stripped_future_fields),
            "out_of_range_fields": list(self.out_of_range_fields),
            "missing_fields": list(self.missing_fields),
        }


@dataclass(frozen=True)
class GuardedTelemetryBatch:
    """Deterministic sorted stream slice truncated at decision_ts."""

    decision_ts: str
    decision_epoch_s: float
    accepted_frames: tuple[GuardedTelemetryFrame, ...]
    rejected_frame_ids: tuple[str, ...]
    diagnostics: tuple[DiagnosticIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_ts": self.decision_ts,
            "decision_epoch_s": self.decision_epoch_s,
            "accepted_count": len(self.accepted_frames),
            "rejected_count": len(self.rejected_frame_ids),
            "accepted_frames": [item.to_dict() for item in self.accepted_frames],
            "rejected_frame_ids": list(self.rejected_frame_ids),
            "diagnostics": [issue.to_dict() for issue in self.diagnostics],
        }
