"""Welford online gradation volatility and robust standardization engine."""

from .contracts import (
    WelfordAccumulatorState,
    WelfordChannelError,
    WelfordStatsSummary,
)
from .service import (
    AggregateWelfordStatService,
    decimal_reference_stats,
    merge_welford_states,
    welford_reduce,
)

__all__ = [
    "AggregateWelfordStatService",
    "WelfordAccumulatorState",
    "WelfordChannelError",
    "WelfordStatsSummary",
    "decimal_reference_stats",
    "merge_welford_states",
    "welford_reduce",
]
