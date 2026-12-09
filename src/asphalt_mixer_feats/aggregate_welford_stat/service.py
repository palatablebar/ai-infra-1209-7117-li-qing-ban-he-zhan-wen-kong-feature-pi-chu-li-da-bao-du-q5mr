"""Single-pass Welford reduction, Chan parallel merge, and constant-channel safe normalization."""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
from typing import Mapping, Sequence

from .contracts import (
    WelfordAccumulatorState,
    WelfordChannelError,
    WelfordStatsSummary,
)

DEFAULT_VARIANCE_EPS = 1e-12
CONSTANT_M2_EPS = 1e-18


def _validate_series(values: Sequence[float | int]) -> list[float]:
    if not isinstance(values, (list, tuple)):
        raise WelfordChannelError("INVALID_SERIES_TYPE", "values must be a list or tuple of numbers")
    cleaned: list[float] = []
    for idx, raw in enumerate(values):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise WelfordChannelError("NON_NUMERIC_SAMPLE", f"Sample at index {idx} is not numeric: {raw!r}")
        num = float(raw)
        if not math.isfinite(num):
            raise WelfordChannelError("NON_FINITE_SAMPLE", f"Sample at index {idx} is non-finite: {num}")
        cleaned.append(num)
    return cleaned


def welford_reduce(values: Sequence[float | int]) -> WelfordAccumulatorState:
    """Compute count, mean, and M2 using centered single-pass Welford recurrence."""
    cleaned = _validate_series(values)
    if not cleaned:
        return WelfordAccumulatorState(count=0, mean=0.0, m2=0.0, minimum=0.0, maximum=0.0)

    count = 0
    mean = 0.0
    m2 = 0.0
    minimum = cleaned[0]
    maximum = cleaned[0]

    for x in cleaned:
        count += 1
        delta = x - mean
        mean += delta / count
        delta2 = x - mean
        m2 += delta * delta2
        if x < minimum:
            minimum = x
        if x > maximum:
            maximum = x

    # Numerical roundoff can make m2 slightly negative on near-zero fluctuations.
    if m2 < 0.0:
        m2 = 0.0

    return WelfordAccumulatorState(
        count=count,
        mean=mean,
        m2=m2,
        minimum=minimum,
        maximum=maximum,
    )


def merge_welford_states(
    left: WelfordAccumulatorState,
    right: WelfordAccumulatorState,
) -> WelfordAccumulatorState:
    """Combine two Welford states deterministically using Chan's parallel formula."""
    if left.count == 0:
        return right
    if right.count == 0:
        return left

    total = left.count + right.count
    delta = right.mean - left.mean
    merged_mean = left.mean + delta * (right.count / total)
    merged_m2 = left.m2 + right.m2 + (delta * delta) * (left.count * right.count / total)
    if merged_m2 < 0.0:
        merged_m2 = 0.0

    return WelfordAccumulatorState(
        count=total,
        mean=merged_mean,
        m2=merged_m2,
        minimum=min(left.minimum, right.minimum),
        maximum=max(left.maximum, right.maximum),
    )


def decimal_reference_stats(values: Sequence[float | int], precision: int = 60) -> tuple[float, float, float]:
    """High-precision Decimal reference (mean, population_var, population_std) for verification."""
    cleaned = _validate_series(values)
    if not cleaned:
        return (0.0, 0.0, 0.0)
    ctx = getcontext().copy()
    ctx.prec = precision
    dec_vals = [Decimal(repr(v)) for v in cleaned]
    n = Decimal(len(dec_vals))
    mean_d = ctx.divide(sum(dec_vals, Decimal(0)), n)
    sq_diffs = [ctx.multiply(ctx.subtract(v, mean_d), ctx.subtract(v, mean_d)) for v in dec_vals]
    var_d = ctx.divide(sum(sq_diffs, Decimal(0)), n)
    std_d = ctx.sqrt(var_d) if var_d > 0 else Decimal(0)
    return (float(mean_d), float(var_d), float(std_d))


class AggregateWelfordStatService:
    """Computes stable gradation volatility statistics and standardized z-scores."""

    def __init__(self, variance_eps: float = DEFAULT_VARIANCE_EPS) -> None:
        if variance_eps <= 0.0 or not math.isfinite(variance_eps):
            raise WelfordChannelError("INVALID_EPS", "variance_eps must be a positive finite float")
        self._variance_eps = float(variance_eps)

    def summarize_channel(
        self,
        channel_name: str,
        values: Sequence[float | int],
    ) -> WelfordStatsSummary:
        """Compute Welford stats and constant-safe z-scores for a gradation or sensor channel."""
        cleaned = _validate_series(values)
        if not cleaned:
            raise WelfordChannelError("EMPTY_CHANNEL", f"Channel '{channel_name}' cannot be empty")

        state = welford_reduce(cleaned)
        pop_var = state.m2 / state.count
        sample_var = state.m2 / (state.count - 1) if state.count > 1 else 0.0
        is_constant = (state.maximum == state.minimum) or (state.m2 <= CONSTANT_M2_EPS)

        if is_constant:
            pop_var = 0.0
            sample_var = 0.0
            pop_std = 0.0
            standardized = tuple(0.0 for _ in cleaned)
        else:
            pop_std = math.sqrt(pop_var)
            # Keep eps inside sqrt(var + eps) to eliminate zero-division risk.
            denom = math.sqrt(pop_var + self._variance_eps)
            standardized = tuple((x - state.mean) / denom for x in cleaned)

        abs_mean = abs(state.mean)
        coeff_var = (pop_std / abs_mean) if abs_mean > 1e-12 else 0.0

        if is_constant:
            band = "CONSTANT"
        elif coeff_var <= 0.015:
            band = "STEADY"
        elif coeff_var <= 0.05:
            band = "MODERATE_DRIFT"
        else:
            band = "VOLATILE"

        return WelfordStatsSummary(
            channel_name=channel_name,
            count=state.count,
            mean=state.mean,
            population_variance=pop_var,
            sample_variance=sample_var,
            population_std=pop_std,
            is_constant_channel=is_constant,
            coeff_of_variation=coeff_var,
            standardized_values=standardized,
            stability_band=band,
        )

    def summarize_frame_channels(
        self,
        channel_map: Mapping[str, Sequence[float | int]],
    ) -> dict[str, WelfordStatsSummary]:
        """Compute Welford summaries across multiple named aggregate/sensor channels."""
        results: dict[str, WelfordStatsSummary] = {}
        for channel_name in sorted(channel_map):
            results[channel_name] = self.summarize_channel(channel_name, channel_map[channel_name])
        return results
