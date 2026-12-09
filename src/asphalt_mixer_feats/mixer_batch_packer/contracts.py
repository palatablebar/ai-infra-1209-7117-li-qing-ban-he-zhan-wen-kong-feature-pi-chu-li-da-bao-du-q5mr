"""Contracts for isolated batch-invariant asphalt mixer sequence packing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class BatchPackError(ValueError):
    """Raised when mixer sequence batch inputs are malformed."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class MixerSequenceStep:
    """Single mixing step inside a batchable sequence (may be padded with valid_mask=False)."""

    discharge_temp_c: float
    bitumen_ratio: float
    mixer_current_a: float
    fines_0075_pct: float
    valid_mask: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "discharge_temp_c": self.discharge_temp_c,
            "bitumen_ratio": self.bitumen_ratio,
            "mixer_current_a": self.mixer_current_a,
            "fines_0075_pct": self.fines_0075_pct,
            "valid_mask": self.valid_mask,
        }


@dataclass(frozen=True)
class MixerSequenceInput:
    """One inference item containing a variable-length step sequence."""

    sample_id: str
    mixer_id: str
    steps: tuple[MixerSequenceStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "mixer_id": self.mixer_id,
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass(frozen=True)
class PackedSampleOutput:
    """Isolated feature vector emitted for one sequence without cross-row leakage."""

    sample_id: str
    mixer_id: str
    valid_steps: int
    padded_steps: int
    all_masked: bool
    feature_vector: tuple[float, ...]
    feature_names: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "mixer_id": self.mixer_id,
            "valid_steps": self.valid_steps,
            "padded_steps": self.padded_steps,
            "all_masked": self.all_masked,
            "feature_vector": list(self.feature_vector),
            "feature_names": list(self.feature_names),
        }


@dataclass(frozen=True)
class PackedBatchResult:
    """Padded batch tensor layout alongside isolated per-sample feature outputs."""

    batch_size: int
    max_seq_len: int
    padded_masks: tuple[tuple[bool, ...], ...]
    samples: tuple[PackedSampleOutput, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_size": self.batch_size,
            "max_seq_len": self.max_seq_len,
            "padded_masks": [list(row) for row in self.padded_masks],
            "samples": [sample.to_dict() for sample in self.samples],
        }
