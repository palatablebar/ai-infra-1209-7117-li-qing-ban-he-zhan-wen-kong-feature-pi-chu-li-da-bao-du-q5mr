"""Three-tier outage fallback mux: nearest valid -> unit baseline -> plant global default."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from .contracts import (
    DEFAULT_SOURCE_PRIORITY,
    FallbackCandidate,
    OutageMuxError,
    OutageResolution,
    SensorChannelFallback,
)


def _parse_ts_epoch(raw_ts: Any) -> float | None:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, bool):
        raise OutageMuxError("INVALID_TIMESTAMP", "Boolean is not a valid timestamp")
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            raise OutageMuxError("INVALID_TIMESTAMP", f"Non-finite timestamp: {raw_ts}")
        return val
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise OutageMuxError("INVALID_TIMESTAMP", f"Empty timestamp: {raw_ts!r}")
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise OutageMuxError("INVALID_TIMESTAMP", f"Unparseable timestamp: {raw_ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


class PyrometerOutageMuxService:
    """Resolves missing sensor readings via order-independent priority arbitration."""

    def __init__(
        self,
        initial_contract: Mapping[str, Any],
        initial_config_hash: str,
        seed_baselines: Mapping[str, Any] | None = None,
    ) -> None:
        self._contract: dict[str, Any] = dict(initial_contract)
        self._config_hash: str = initial_config_hash
        self._seed_baselines: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (seed_baselines or {}).get("unit_baselines", {}).items()
        }
        self._cache: dict[str, OutageResolution] = {}
        self._invalidation_count: int = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def invalidate_cache(
        self,
        new_config_hash: str,
        new_contract: Mapping[str, Any] | None = None,
    ) -> None:
        """Clear cached fallback decisions upon contract version change."""
        self._cache.clear()
        self._config_hash = new_config_hash
        if new_contract is not None:
            self._contract = dict(new_contract)
        self._invalidation_count += 1

    def _policy(self) -> dict[str, Any]:
        return dict(self._contract.get("outage_policy", {}))

    def _priority_table(self) -> dict[str, int]:
        custom = self._policy().get("source_priority")
        if isinstance(custom, Mapping):
            return {str(k): int(v) for k, v in custom.items()}
        return dict(DEFAULT_SOURCE_PRIORITY)

    def _unit_sliding_baseline(self, mixer_id: str, silo_id: str, field: str) -> float | None:
        window_size = max(1, int(self._policy().get("baseline_window_size", 10)))
        unit_entry = self._seed_baselines.get(mixer_id)
        if unit_entry is None:
            for candidate in self._seed_baselines.values():
                if candidate.get("silo_id") == silo_id:
                    unit_entry = candidate
                    break
        if unit_entry is None:
            return None
        series = unit_entry.get(field)
        if not isinstance(series, (list, tuple)) or not series:
            return None
        tail = [float(x) for x in series[-window_size:] if isinstance(x, (int, float)) and not isinstance(x, bool)]
        if not tail:
            return None
        return round(sum(tail) / len(tail), 6)

    def _plant_default(self, field: str) -> float:
        defaults = self._policy().get("plant_defaults", {})
        if field not in defaults:
            raise OutageMuxError("MISSING_PLANT_DEFAULT", f"No plant global default configured for '{field}'")
        return float(defaults[field])

    def resolve_channel(
        self,
        *,
        mixer_id: str,
        silo_id: str,
        field: str,
        decision_ts: str | float | int,
        live_value: float | None = None,
        candidates: Sequence[Mapping[str, Any] | FallbackCandidate] = (),
    ) -> SensorChannelFallback:
        """Resolve a single sensor channel deterministically regardless of candidate ordering."""
        decision_epoch = _parse_ts_epoch(decision_ts)
        if decision_epoch is None:
            raise OutageMuxError("MISSING_DECISION_TS", "decision_ts is required")

        policy = self._policy()
        max_lag_s = float(policy.get("max_neighbor_lag_s", 45.0))
        priorities = self._priority_table()

        eligible: list[tuple[int, float, str, float, float | None]] = []
        rejected: list[dict[str, str]] = []

        if live_value is not None and not isinstance(live_value, bool) and math.isfinite(float(live_value)):
            eligible.append((priorities.get("live_sensor", 0), 0.0, "live_sensor", float(live_value), 0.0))

        for raw in candidates:
            if isinstance(raw, FallbackCandidate):
                cand = raw
            elif isinstance(raw, Mapping):
                src = str(raw.get("source") or "").strip()
                val = raw.get("value")
                if not src or val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
                    rejected.append({"source": src or "unknown", "reason": "INVALID_CANDIDATE_VALUE"})
                    continue
                cand = FallbackCandidate(
                    source=src,
                    value=float(val),
                    ts=raw.get("ts"),
                    unit_id=raw.get("unit_id"),
                )
            else:
                raise OutageMuxError("INVALID_CANDIDATE", "Candidate must be mapping or FallbackCandidate")

            if cand.source not in priorities:
                rejected.append({"source": cand.source, "reason": "UNKNOWN_FALLBACK_SOURCE"})
                continue
            if not math.isfinite(cand.value):
                rejected.append({"source": cand.source, "reason": "NON_FINITE_VALUE"})
                continue

            lag_s: float | None = None
            if cand.ts is not None:
                cand_epoch = _parse_ts_epoch(cand.ts)
                if cand_epoch is not None:
                    lag_s = decision_epoch - cand_epoch
                    if lag_s < 0.0:
                        rejected.append({"source": cand.source, "reason": "FUTURE_CANDIDATE_REJECTED"})
                        continue
                    if cand.source == "nearest_valid" and lag_s > max_lag_s:
                        rejected.append(
                            {
                                "source": cand.source,
                                "reason": f"NEIGHBOR_LAG_EXCEEDED({lag_s:.1f}s>{max_lag_s:.1f}s)",
                            }
                        )
                        continue
            elif cand.source == "nearest_valid":
                rejected.append({"source": cand.source, "reason": "NEAREST_VALID_MISSING_TS"})
                continue

            rank_lag = lag_s if lag_s is not None else 0.0
            eligible.append((priorities[cand.source], rank_lag, cand.source, cand.value, lag_s))

        # Inject seeded unit sliding baseline & plant global default so 3-tier fallback always terminates.
        unit_baseline = self._unit_sliding_baseline(mixer_id, silo_id, field)
        if unit_baseline is not None:
            eligible.append(
                (priorities.get("unit_sliding_baseline", 2), 0.0, "unit_sliding_baseline", unit_baseline, None)
            )

        global_default = self._plant_default(field)
        eligible.append(
            (priorities.get("plant_global_default", 3), 0.0, "plant_global_default", global_default, None)
        )

        # Deterministic total order: lowest tier priority, then smallest lag, then source name, then value
        eligible.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        winner = eligible[0]

        conflict_notes: list[str] = []
        distinct_sources = sorted({item[2] for item in eligible})
        if len(distinct_sources) > 1:
            conflict_notes.append(
                f"arbitrated {len(distinct_sources)} sources ({', '.join(distinct_sources)}) -> {winner[2]}"
            )

        return SensorChannelFallback(
            field=field,
            resolved_value=round(winner[3], 6),
            winning_source=winner[2],
            tier_index=winner[0],
            lag_seconds=winner[4],
            rejected_candidates=tuple(sorted(rejected, key=lambda d: (d["source"], d["reason"]))),
            conflict_notes=tuple(conflict_notes),
        )

    def resolve_frame(
        self,
        *,
        mixer_id: str,
        silo_id: str,
        decision_ts: str | float | int,
        sensors: Mapping[str, Any],
        extra_candidates: Mapping[str, Sequence[Mapping[str, Any] | FallbackCandidate]] | None = None,
    ) -> OutageResolution:
        """Resolve all missing canonical channels in a telemetry frame with config_hash caching."""
        defaults = self._policy().get("plant_defaults", {})
        target_fields = sorted(defaults.keys())
        sig_obj = {
            "mixer_id": mixer_id,
            "silo_id": silo_id,
            "decision_ts": str(decision_ts),
            "sensors": {k: sensors.get(k) for k in target_fields},
            "extra": {
                k: [
                    c.to_dict() if isinstance(c, FallbackCandidate) else dict(c)
                    for c in v
                ]
                for k, v in sorted((extra_candidates or {}).items())
            },
        }
        cache_key = (
            self._config_hash
            + ":"
            + hashlib.sha256(json.dumps(sig_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            return OutageResolution(
                mixer_id=cached.mixer_id,
                silo_id=cached.silo_id,
                decision_ts=cached.decision_ts,
                config_hash=cached.config_hash,
                cache_hit=True,
                resolved_sensors=dict(cached.resolved_sensors),
                channel_reports=dict(cached.channel_reports),
            )

        resolved_sensors: dict[str, float] = {}
        channel_reports: dict[str, SensorChannelFallback] = {}
        for field in target_fields:
            raw_val = sensors.get(field)
            live_val = float(raw_val) if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) else None
            cands = (extra_candidates or {}).get(field, ())
            report = self.resolve_channel(
                mixer_id=mixer_id,
                silo_id=silo_id,
                field=field,
                decision_ts=decision_ts,
                live_value=live_val,
                candidates=cands,
            )
            resolved_sensors[field] = report.resolved_value
            channel_reports[field] = report

        res = OutageResolution(
            mixer_id=mixer_id,
            silo_id=silo_id,
            decision_ts=str(decision_ts),
            config_hash=self._config_hash,
            cache_hit=False,
            resolved_sensors=resolved_sensors,
            channel_reports=channel_reports,
        )
        self._cache[cache_key] = res
        return res
