"""Causal point-in-time stream parser and future-leakage sanitizer."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Mapping, Sequence

from .contracts import (
    ALIAS_FIELD_GROUPS,
    FUTURE_LABEL_FIELDS,
    SENSOR_PHYSICAL_LIMITS,
    AsphaltStreamError,
    DiagnosticIssue,
    GuardedTelemetryBatch,
    GuardedTelemetryFrame,
)

_EMPTY_SENTINELS = frozenset({"", "na", "n/a", "null", "none", "nan", "-", "--", "offline"})


def parse_iso_utc_seconds(raw_ts: Any) -> float:
    """Parse an ISO-8601 timestamp or numeric epoch into UTC epoch seconds."""
    if isinstance(raw_ts, bool):
        raise AsphaltStreamError("INVALID_TIMESTAMP", "Boolean value is not a valid timestamp")
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            raise AsphaltStreamError("INVALID_TIMESTAMP", f"Non-finite numeric timestamp: {raw_ts}")
        return val
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise AsphaltStreamError("INVALID_TIMESTAMP", f"Empty or non-string timestamp: {raw_ts!r}")
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AsphaltStreamError("INVALID_TIMESTAMP", f"Unparseable ISO timestamp: {raw_ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def _is_sentinel_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() in _EMPTY_SENTINELS:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    return False


class AsphaltStreamGuardService:
    """Guards real-time asphalt mixing telemetry against causal time leakage."""

    def __init__(self, future_fields: frozenset[str] | None = None) -> None:
        self._future_fields = future_fields or FUTURE_LABEL_FIELDS

    def _detect_future_keys(self, payload: Mapping[str, Any], sensors: Mapping[str, Any]) -> list[str]:
        flagged: set[str] = set()
        for key in payload:
            if key in self._future_fields or key.startswith("future_"):
                flagged.add(key)
        for key in sensors:
            if key in self._future_fields or key.startswith("future_"):
                flagged.add(key)
        return sorted(flagged)

    def _sanitize_sensors(
        self,
        frame_id: str,
        raw_sensors: Mapping[str, Any],
        schema_generation: str,
        diagnostics: list[DiagnosticIssue],
    ) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
        cleaned: dict[str, Any] = {}
        out_of_range: list[str] = []
        missing_fields: list[str] = []

        for key, value in raw_sensors.items():
            if key in self._future_fields or key.startswith("future_"):
                continue
            if _is_sentinel_missing(value):
                cleaned[key] = None
                missing_fields.append(key)
                diagnostics.append(
                    DiagnosticIssue(
                        frame_id=frame_id,
                        code="SENSOR_SIGNAL_MISSING",
                        detail=f"Sensor channel '{key}' reported missing or sentinel value",
                        severity="info",
                    )
                )
                continue

            if isinstance(value, str) and schema_generation == "v1":
                cleaned[key] = value.strip()
                continue

            if isinstance(value, (int, float)) and not isinstance(value, bool):
                num = float(value)
                bounds = self._bounds_for_key(key)
                if bounds is not None and (num < bounds[0] or num > bounds[1]):
                    cleaned[key] = None
                    out_of_range.append(key)
                    missing_fields.append(key)
                    diagnostics.append(
                        DiagnosticIssue(
                            frame_id=frame_id,
                            code="SENSOR_OUT_OF_RANGE",
                            detail=f"Channel '{key}'={num} outside physical range [{bounds[0]}, {bounds[1]}]",
                            severity="warn",
                        )
                    )
                else:
                    cleaned[key] = num
            else:
                cleaned[key] = value

        return cleaned, tuple(sorted(out_of_range)), tuple(sorted(set(missing_fields)))

    def _bounds_for_key(self, key: str) -> tuple[float, float] | None:
        if key in SENSOR_PHYSICAL_LIMITS:
            return SENSOR_PHYSICAL_LIMITS[key]
        for canonical, aliases in ALIAS_FIELD_GROUPS.items():
            if key in aliases and key not in {"asphalt_pct"}:
                return SENSOR_PHYSICAL_LIMITS.get(canonical)
        if key == "asphalt_pct":
            return (1.0, 12.0)
        return None

    def _sanitize_sieve_series(self, raw_series: Any) -> tuple[float, ...]:
        if raw_series is None:
            return ()
        if not isinstance(raw_series, (list, tuple)):
            raise AsphaltStreamError("INVALID_SIEVE_SERIES", "sieve_series_g must be a sequence of numbers")
        result: list[float] = []
        for item in raw_series:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise AsphaltStreamError("INVALID_SIEVE_SERIES", f"Invalid sieve mass value: {item!r}")
            num = float(item)
            if not math.isfinite(num) or num < 0.0:
                raise AsphaltStreamError("INVALID_SIEVE_SERIES", f"Non-physical sieve mass: {num}")
            result.append(num)
        return tuple(result)

    def guard_stream(
        self,
        records: Sequence[Mapping[str, Any]],
        decision_ts: str | float | int,
        *,
        strict_reject_future_labels: bool = False,
    ) -> GuardedTelemetryBatch:
        """Filter records by event_ts <= decision_ts, strip future labels, and deduplicate by frame_id."""
        if not isinstance(records, (list, tuple)):
            raise AsphaltStreamError("INVALID_STREAM", "records must be a list or tuple")
        decision_epoch = parse_iso_utc_seconds(decision_ts)
        decision_ts_str = str(decision_ts)

        diagnostics: list[DiagnosticIssue] = []
        rejected_ids: list[str] = []
        deduped: dict[str, GuardedTelemetryFrame] = {}

        for idx, rec in enumerate(records):
            if not isinstance(rec, Mapping):
                raise AsphaltStreamError("INVALID_RECORD", f"Record at index {idx} must be a mapping")
            frame_id = str(rec.get("frame_id") or f"FRAME-{idx:04d}").strip()
            mixer_id = str(rec.get("mixer_id") or "").strip()
            silo_id = str(rec.get("silo_id") or "").strip()
            if not mixer_id or not silo_id:
                raise AsphaltStreamError("MISSING_UNIT_ID", f"Frame '{frame_id}' requires non-empty mixer_id and silo_id")

            raw_event_ts = rec.get("event_ts")
            event_epoch = parse_iso_utc_seconds(raw_event_ts)
            rec_decision_ts = rec.get("decision_ts", decision_ts_str)
            rec_decision_epoch = parse_iso_utc_seconds(rec_decision_ts)
            cutoff_epoch = min(decision_epoch, rec_decision_epoch)

            if event_epoch > cutoff_epoch:
                rejected_ids.append(frame_id)
                diagnostics.append(
                    DiagnosticIssue(
                        frame_id=frame_id,
                        code="FUTURE_EVENT_TRUNCATED",
                        detail=f"event_ts {raw_event_ts} exceeds decision cutoff {decision_ts_str}",
                        severity="warn",
                    )
                )
                continue

            raw_sensors = rec.get("sensors")
            if not isinstance(raw_sensors, Mapping):
                raise AsphaltStreamError("MISSING_SENSORS", f"Frame '{frame_id}' sensors must be a mapping")

            schema_gen = str(rec.get("schema_generation") or "v3").strip().lower()
            if schema_gen not in {"v1", "v2", "v3"}:
                raise AsphaltStreamError("UNSUPPORTED_SCHEMA_GEN", f"Unsupported schema generation: {schema_gen}")

            future_keys = self._detect_future_keys(rec, raw_sensors)
            if future_keys:
                diagnostics.append(
                    DiagnosticIssue(
                        frame_id=frame_id,
                        code="FUTURE_LABEL_STRIPPED",
                        detail=f"Removed post-paving/future fields: {', '.join(future_keys)}",
                        severity="warn",
                    )
                )
                if strict_reject_future_labels:
                    rejected_ids.append(frame_id)
                    continue

            cleaned_sensors, out_of_range, missing_fields = self._sanitize_sensors(
                frame_id=frame_id,
                raw_sensors=raw_sensors,
                schema_generation=schema_gen,
                diagnostics=diagnostics,
            )
            sieve_series = self._sanitize_sieve_series(rec.get("sieve_series_g"))

            candidate = GuardedTelemetryFrame(
                frame_id=frame_id,
                mixer_id=mixer_id,
                silo_id=silo_id,
                event_ts=str(raw_event_ts),
                event_epoch_s=event_epoch,
                decision_ts=str(rec_decision_ts),
                decision_epoch_s=cutoff_epoch,
                schema_generation=schema_gen,
                sensors=cleaned_sensors,
                sieve_series_g=sieve_series,
                stripped_future_fields=tuple(future_keys),
                out_of_range_fields=out_of_range,
                missing_fields=missing_fields,
            )

            existing = deduped.get(frame_id)
            if existing is None or candidate.event_epoch_s > existing.event_epoch_s:
                if existing is not None:
                    diagnostics.append(
                        DiagnosticIssue(
                            frame_id=frame_id,
                            code="DUPLICATE_FRAME_SUPERSEDED",
                            detail=f"Replaced older duplicate frame at {existing.event_ts} with {candidate.event_ts}",
                            severity="info",
                        )
                    )
                deduped[frame_id] = candidate

        ordered_frames = tuple(
            sorted(deduped.values(), key=lambda f: (f.event_epoch_s, f.mixer_id, f.frame_id))
        )
        return GuardedTelemetryBatch(
            decision_ts=decision_ts_str,
            decision_epoch_s=decision_epoch,
            accepted_frames=ordered_frames,
            rejected_frame_ids=tuple(sorted(set(rejected_ids))),
            diagnostics=tuple(diagnostics),
        )
