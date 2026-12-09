"""Contracts for single-pass Welford gradation statistics and standardized fluctuations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class WelfordChannelError(ValueError):
    """Raised when gradation input contains non-finite or malformed numeric entries."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class WelfordAccumulatorState:
    """Immutable sufficient statistics state compatible with Chan parallel merging."""

    count: int
    mean: float
    m2: float
    minimum: float
    maximum: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "m2": self.m2,
            "minimum": self.minimum,
            "maximum": self.maximum,
        }


@dataclass(frozen=True)
class WelfordStatsSummary:
    """Numerical summary and standardized volatility vector for an aggregate channel."""

    channel_name: str
    count: int
    mean: float
    population_variance: float
    sample_variance: float
    population_std: float
    is_constant_channel: bool
    coeff_of_variation: float
    standardized_values: tuple[float, ...]
    stability_band: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_name": self.channel_name,
            "count": self.count,
            "mean": self.mean,
            "population_variance": self.population_variance,
            "sample_variance": self.sample_variance,
            "population_std": self.population_std,
            "is_constant_channel": self.is_constant_channel,
            "coeff_of_variation": self.coeff_of_variation,
            "standardized_values": list(self.standardized_values),
            "stability_band": self.stability_band,
        }
