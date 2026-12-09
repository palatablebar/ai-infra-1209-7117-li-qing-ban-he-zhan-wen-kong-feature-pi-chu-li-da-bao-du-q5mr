"""Contracts for 3-tier pyrometer/sensor outage fallback and priority arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_SOURCE_PRIORITY: dict[str, int] = {
    "live_sensor": 0,
    "nearest_valid": 1,
    "unit_sliding_baseline": 2,
    "plant_global_default": 3,
}


class OutageMuxError(ValueError):
    """Raised when outage fallback inputs or source specifications are invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class FallbackCandidate:
    """Candidate reading proposed for an outaged sensor channel."""

    source: str
    value: float
    ts: str | float | int | None = None
    unit_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "value": self.value,
            "ts": self.ts,
            "unit_id": self.unit_id,
        }


@dataclass(frozen=True)
class SensorChannelFallback:
    """Resolved value and arbitration evidence for one sensor channel."""

    field: str
    resolved_value: float
    winning_source: str
    tier_index: int
    lag_seconds: float | None
    rejected_candidates: tuple[dict[str, str], ...]
    conflict_notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "resolved_value": self.resolved_value,
            "winning_source": self.winning_source,
            "tier_index": self.tier_index,
            "lag_seconds": self.lag_seconds,
            "rejected_candidates": list(self.rejected_candidates),
            "conflict_notes": list(self.conflict_notes),
        }


@dataclass(frozen=True)
class OutageResolution:
    """Full frame outage resolution result bound to active contract config_hash."""

    mixer_id: str
    silo_id: str
    decision_ts: str
    config_hash: str
    cache_hit: bool
    resolved_sensors: dict[str, float]
    channel_reports: dict[str, SensorChannelFallback]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mixer_id": self.mixer_id,
            "silo_id": self.silo_id,
            "decision_ts": self.decision_ts,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "resolved_sensors": dict(self.resolved_sensors),
            "channel_reports": {k: v.to_dict() for k, v in self.channel_reports.items()},
        }
