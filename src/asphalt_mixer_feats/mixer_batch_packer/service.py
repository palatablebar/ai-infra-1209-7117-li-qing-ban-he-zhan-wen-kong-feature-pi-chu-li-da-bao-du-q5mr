"""Strictly isolated batch packer ensuring batch=1 and mixed-length batch invariance."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from asphalt_mixer_feats.aggregate_welford_stat.service import welford_reduce

from .contracts import (
    BatchPackError,
    MixerSequenceInput,
    MixerSequenceStep,
    PackedBatchResult,
    PackedSampleOutput,
)

FEATURE_NAMES: tuple[str, ...] = (
    "ema_discharge_temp_c",
    "last_discharge_temp_c",
    "mean_bitumen_ratio",
    "peak_current_ratio",
    "fines_std_pct",
    "thermal_step_delta_c",
)


def _coerce_step(raw: Mapping[str, Any] | MixerSequenceStep) -> MixerSequenceStep:
    if isinstance(raw, MixerSequenceStep):
        step = raw
    elif isinstance(raw, Mapping):
        valid = bool(raw.get("valid_mask", True))
        # For padded slots, coerce non-finite sentinel values safely when valid_mask is False
        def _num(key: str, default: float) -> float:
            val = raw.get(key, default)
            if val is None:
                return default
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                if not valid:
                    return default
                raise BatchPackError("INVALID_STEP_VALUE", f"Channel '{key}' must be numeric: {val!r}")
            num = float(val)
            if not math.isfinite(num):
                if not valid:
                    return default
                raise BatchPackError("NON_FINITE_STEP_VALUE", f"Channel '{key}' is non-finite")
            return num

        step = MixerSequenceStep(
            discharge_temp_c=_num("discharge_temp_c", 0.0),
            bitumen_ratio=_num("bitumen_ratio", 0.0),
            mixer_current_a=_num("mixer_current_a", 0.0),
            fines_0075_pct=_num("fines_0075_pct", 0.0),
            valid_mask=valid,
        )
    else:
        raise BatchPackError("INVALID_STEP", "Sequence step must be mapping or MixerSequenceStep")

    if step.valid_mask:
        for val in (step.discharge_temp_c, step.bitumen_ratio, step.mixer_current_a, step.fines_0075_pct):
            if not math.isfinite(val):
                raise BatchPackError("NON_FINITE_STEP_VALUE", "Valid step contains non-finite value")
    return step


def _coerce_sequence(raw: Mapping[str, Any] | MixerSequenceInput, idx: int) -> MixerSequenceInput:
    if isinstance(raw, MixerSequenceInput):
        return raw
    if not isinstance(raw, Mapping):
        raise BatchPackError("INVALID_SAMPLE", f"Sample at index {idx} must be a mapping")
    sample_id = str(raw.get("sample_id") or f"SAMPLE-{idx:03d}").strip()
    mixer_id = str(raw.get("mixer_id") or "MIXER-A1").strip()
    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
        raise BatchPackError("EMPTY_STEPS", f"Sample '{sample_id}' requires non-empty steps")
    steps = tuple(_coerce_step(s) for s in raw_steps)
    return MixerSequenceInput(sample_id=sample_id, mixer_id=mixer_id, steps=steps)


class MixerBatchPackerService:
    """Packs variable-length mixer sequences with strict row isolation and mask propagation."""

    def __init__(self, ema_alpha: float = 0.4, nominal_current_a: float = 148.0) -> None:
        if not (0.0 < ema_alpha <= 1.0):
            raise BatchPackError("INVALID_EMA_ALPHA", "ema_alpha must lie in (0, 1]")
        if nominal_current_a <= 0.0:
            raise BatchPackError("INVALID_NOMINAL_CURRENT", "nominal_current_a must be positive")
        self._ema_alpha = float(ema_alpha)
        self._nominal_current_a = float(nominal_current_a)

    def _pad_sequence(
        self,
        steps: tuple[MixerSequenceStep, ...],
        target_len: int,
    ) -> tuple[tuple[MixerSequenceStep, ...], tuple[bool, ...]]:
        # Use extreme sentinel numbers in padded slots to verify mask isolation mathematically.
        pad_step = MixerSequenceStep(
            discharge_temp_c=9999.0,
            bitumen_ratio=9.99,
            mixer_current_a=99999.0,
            fines_0075_pct=99.0,
            valid_mask=False,
        )
        pad_count = max(0, target_len - len(steps))
        padded_steps = steps + (pad_step,) * pad_count
        mask = tuple(step.valid_mask for step in padded_steps)
        return padded_steps, mask

    def _reduce_isolated_sequence(
        self,
        sample: MixerSequenceInput,
        padded_steps: tuple[MixerSequenceStep, ...],
        mask: tuple[bool, ...],
    ) -> PackedSampleOutput:
        valid_steps = [step for step, is_valid in zip(padded_steps, mask) if is_valid]
        padded_count = len(padded_steps) - len(valid_steps)

        if not valid_steps:
            return PackedSampleOutput(
                sample_id=sample.sample_id,
                mixer_id=sample.mixer_id,
                valid_steps=0,
                padded_steps=padded_count,
                all_masked=True,
                feature_vector=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                feature_names=FEATURE_NAMES,
            )

        ema_temp = valid_steps[0].discharge_temp_c
        bitumen_sum = 0.0
        peak_current = 0.0
        fines_vals: list[float] = []

        for step in valid_steps:
            ema_temp = self._ema_alpha * step.discharge_temp_c + (1.0 - self._ema_alpha) * ema_temp
            bitumen_sum += step.bitumen_ratio
            if step.mixer_current_a > peak_current:
                peak_current = step.mixer_current_a
            fines_vals.append(step.fines_0075_pct)

        last_temp = valid_steps[-1].discharge_temp_c
        first_temp = valid_steps[0].discharge_temp_c
        mean_bitumen = bitumen_sum / len(valid_steps)
        peak_current_ratio = peak_current / self._nominal_current_a

        welford_fines = welford_reduce(fines_vals)
        fines_std = math.sqrt(welford_fines.m2 / welford_fines.count) if welford_fines.count > 0 else 0.0
        thermal_delta = last_temp - first_temp

        vec = (
            round(ema_temp, 8),
            round(last_temp, 8),
            round(mean_bitumen, 8),
            round(peak_current_ratio, 8),
            round(fines_std, 8),
            round(thermal_delta, 8),
        )
        return PackedSampleOutput(
            sample_id=sample.sample_id,
            mixer_id=sample.mixer_id,
            valid_steps=len(valid_steps),
            padded_steps=padded_count,
            all_masked=False,
            feature_vector=vec,
            feature_names=FEATURE_NAMES,
        )

    def pack_single(self, sample: Mapping[str, Any] | MixerSequenceInput) -> PackedSampleOutput:
        """Run isolated batch=1 feature reduction without cross-sample state."""
        coerced = _coerce_sequence(sample, 0)
        mask = tuple(step.valid_mask for step in coerced.steps)
        return self._reduce_isolated_sequence(coerced, coerced.steps, mask)

    def pack_batch(
        self,
        samples: Sequence[Mapping[str, Any] | MixerSequenceInput],
        *,
        pad_to_len: int | None = None,
    ) -> PackedBatchResult:
        """Pack mixed-length sequences to uniform length while preserving exact batch=1 parity."""
        if not isinstance(samples, (list, tuple)) or not samples:
            raise BatchPackError("EMPTY_BATCH", "samples must be a non-empty sequence")
        coerced = [_coerce_sequence(item, idx) for idx, item in enumerate(samples)]
        max_len = max(len(item.steps) for item in coerced)
        if pad_to_len is not None:
            if pad_to_len < max_len:
                raise BatchPackError("PAD_LEN_TOO_SMALL", f"pad_to_len={pad_to_len} < max_len={max_len}")
            max_len = pad_to_len

        padded_masks: list[tuple[bool, ...]] = []
        outputs: list[PackedSampleOutput] = []
        for item in coerced:
            padded_steps, mask = self._pad_sequence(item.steps, max_len)
            padded_masks.append(mask)
            outputs.append(self._reduce_isolated_sequence(item, padded_steps, mask))

        return PackedBatchResult(
            batch_size=len(outputs),
            max_seq_len=max_len,
            padded_masks=tuple(padded_masks),
            samples=tuple(outputs),
        )

    def max_batch_invariance_error(
        self,
        samples: Sequence[Mapping[str, Any] | MixerSequenceInput],
    ) -> float:
        """Measure maximum L-infinity difference between batch=1 and mixed-length batch packing."""
        batched = self.pack_batch(samples)
        max_err = 0.0
        for raw, batch_out in zip(samples, batched.samples):
            single_out = self.pack_single(raw)
            for a, b in zip(single_out.feature_vector, batch_out.feature_vector):
                diff = abs(a - b)
                if diff > max_err:
                    max_err = diff
        return max_err
