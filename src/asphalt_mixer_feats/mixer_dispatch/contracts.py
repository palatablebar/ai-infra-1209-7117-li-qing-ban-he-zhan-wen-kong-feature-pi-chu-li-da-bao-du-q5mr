"""Contracts for peak-paving mixed-batch dispatch, contract pins, and temperature receipts.

The dispatch subsystem decides *which pots share a packed batch* and *which batch
discharges first*, pins one immutable oil-ratio/temperature contract snapshot per
dispatch run (so concurrent contract publish/rollback can never mix old and new
parameters inside one batch), and emits a per-pot temperature-control receipt that
records the grouping reason and the effective contract version/config hash.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

#: Estimated bytes of one padded step slot (4 float64 channels + mask + refs).
#: Used for transparent peak-memory accounting; the planner's strict cost signal is
#: the padded slot count ``n_groups * max_seq_len`` which the real packer layout uses.
DEFAULT_BYTES_PER_SLOT = 64
DEFAULT_EMA_ALPHA = 0.4
DEFAULT_NOMINAL_CURRENT_A = 148.0
DEFAULT_STEP_DURATION_S = 1.0
DEFAULT_FIXED_CYCLE_S = 0.0
DEFAULT_MAX_GROUP_SIZE = 4

#: Alignment tolerance shared with the batch-invariance contract (SPEC 2.4).
ALIGNMENT_TOLERANCE = 1e-6

# Grouping reason codes (stable identifiers used in receipts and audits).
REASON_LENGTH_MATCH = "LENGTH_HOMOGENEOUS_BUCKET"
REASON_CROSS_SILO_FILL = "CROSS_SILO_POOL_FILL"
REASON_CAPACITY_FILL = "CAPACITY_SLOT_FILL"
REASON_MEMORY_SPLIT = "MEMORY_BUDGET_SPLIT"
REASON_SOLO_LONG = "SOLO_LONG_POT"
REASON_SOLO_RESIDUAL = "SOLO_RESIDUAL_GROUP"
REASON_ARRIVAL_CHUNK = "ARRIVAL_ORDER_CHUNK"
REASON_SILO_AFFINITY = "SILO_AFFINITY_GROUP"

DISPATCH_STRATEGIES = (
    "length_aware",
    "length_sorted",
    "arrival_chunk",
    "single_batch",
)
DISCHARGE_ORDERS = ("shortest_first", "longest_first", "plan_order")
SILO_POLICIES = ("cross", "same")


class DispatchError(ValueError):
    """Raised when dispatch planning, contract pinning, or receipts are malformed."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class ThermalControlParams:
    """Contract-derived parameters that shape per-pot temperature control features."""

    contract_version: int
    config_hash: str
    ema_alpha: float = DEFAULT_EMA_ALPHA
    nominal_current_a: float = DEFAULT_NOMINAL_CURRENT_A
    temp_target_c: float = 165.0
    temp_min_c: float = 115.0
    temp_max_c: float = 205.0
    temp_tolerance_c: float = 12.0
    bitumen_target: float = 0.048
    bitumen_min: float = 0.03
    bitumen_max: float = 0.072
    step_duration_s: float = DEFAULT_STEP_DURATION_S
    fixed_cycle_s: float = DEFAULT_FIXED_CYCLE_S
    bytes_per_slot: int = DEFAULT_BYTES_PER_SLOT
    max_group_size: int = DEFAULT_MAX_GROUP_SIZE
    memory_slot_budget: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "config_hash": self.config_hash,
            "ema_alpha": self.ema_alpha,
            "nominal_current_a": self.nominal_current_a,
            "temp_target_c": self.temp_target_c,
            "temp_min_c": self.temp_min_c,
            "temp_max_c": self.temp_max_c,
            "temp_tolerance_c": self.temp_tolerance_c,
            "bitumen_target": self.bitumen_target,
            "bitumen_min": self.bitumen_min,
            "bitumen_max": self.bitumen_max,
            "step_duration_s": self.step_duration_s,
            "fixed_cycle_s": self.fixed_cycle_s,
            "bytes_per_slot": self.bytes_per_slot,
            "max_group_size": self.max_group_size,
            "memory_slot_budget": self.memory_slot_budget,
        }


@dataclass(frozen=True)
class ContractPin:
    """Immutable snapshot of one contract revision bound to a dispatch run."""

    pin_id: str
    contract_version: int
    config_hash: str
    payload: Mapping[str, Any]
    pinned_at: str
    source: str = "active"  # active | revision | explicit

    def control_params(self, overrides: Mapping[str, Any] | None = None) -> ThermalControlParams:
        return extract_control_params(
            self.payload,
            contract_version=self.contract_version,
            config_hash=self.config_hash,
            overrides=overrides,
        )

    def fingerprint(self) -> str:
        """Stable SHA-256 fingerprint of the control-relevant contract subset."""
        import hashlib
        import json

        params = self.control_params()
        canonical = json.dumps(params.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id,
            "contract_version": self.contract_version,
            "config_hash": self.config_hash,
            "pinned_at": self.pinned_at,
            "source": self.source,
            "parameter_fingerprint": self.fingerprint(),
            "control_params": self.control_params().to_dict(),
        }


def _as_float(value: Any, default: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def extract_control_params(
    contract: Mapping[str, Any],
    *,
    contract_version: int,
    config_hash: str,
    overrides: Mapping[str, Any] | None = None,
) -> ThermalControlParams:
    """Extract temperature/bitumen control parameters from a contract payload.

    The optional ``dispatch_control`` section carries dispatch cost-model knobs and
    packer hyper-parameters; missing sections fall back to the historical defaults so
    v1 contracts keep the original packer behaviour.
    """
    temp = contract.get("temp_bounds_c", {}) if isinstance(contract.get("temp_bounds_c"), Mapping) else {}
    bitumen = contract.get("bitumen_ratio_bounds", {}) if isinstance(
        contract.get("bitumen_ratio_bounds"), Mapping
    ) else {}
    current = contract.get("current_bounds_a", {}) if isinstance(contract.get("current_bounds_a"), Mapping) else {}
    dc = contract.get("dispatch_control", {}) if isinstance(contract.get("dispatch_control"), Mapping) else {}
    ov = overrides or {}

    ema_alpha = _as_float(ov.get("ema_alpha", dc.get("ema_alpha", DEFAULT_EMA_ALPHA)), DEFAULT_EMA_ALPHA)
    if not (0.0 < ema_alpha <= 1.0):
        raise DispatchError("INVALID_EMA_ALPHA", f"dispatch_control.ema_alpha must lie in (0, 1], got {ema_alpha}")

    nominal_current = _as_float(
        ov.get("nominal_current_a", current.get("target", DEFAULT_NOMINAL_CURRENT_A)),
        DEFAULT_NOMINAL_CURRENT_A,
    )
    if nominal_current <= 0:
        raise DispatchError("INVALID_NOMINAL_CURRENT", "current_bounds_a.target must be positive")

    step_duration = _as_float(ov.get("step_duration_s", dc.get("step_duration_s", DEFAULT_STEP_DURATION_S)), 1.0)
    fixed_cycle = _as_float(ov.get("fixed_cycle_s", dc.get("fixed_cycle_s", DEFAULT_FIXED_CYCLE_S)), 0.0)
    bytes_per_slot = int(_as_float(ov.get("bytes_per_slot", dc.get("bytes_per_slot", DEFAULT_BYTES_PER_SLOT)), DEFAULT_BYTES_PER_SLOT))
    max_group_size = int(_as_float(ov.get("max_group_size", dc.get("max_group_size", DEFAULT_MAX_GROUP_SIZE)), DEFAULT_MAX_GROUP_SIZE))
    budget_raw = ov.get("memory_slot_budget", dc.get("memory_slot_budget"))
    memory_budget = int(budget_raw) if budget_raw is not None else None
    if max_group_size < 1:
        raise DispatchError("INVALID_GROUP_SIZE", "max_group_size must be >= 1")
    if bytes_per_slot < 1:
        raise DispatchError("INVALID_SLOT_BYTES", "bytes_per_slot must be >= 1")
    if memory_budget is not None and memory_budget < 1:
        raise DispatchError("INVALID_MEMORY_BUDGET", "memory_slot_budget must be >= 1 or null")

    return ThermalControlParams(
        contract_version=int(contract_version),
        config_hash=str(config_hash),
        ema_alpha=ema_alpha,
        nominal_current_a=nominal_current,
        temp_target_c=_as_float(temp.get("target"), 165.0),
        temp_min_c=_as_float(temp.get("min"), 115.0),
        temp_max_c=_as_float(temp.get("max"), 205.0),
        temp_tolerance_c=max(_as_float(temp.get("tolerance"), 12.0), 1e-6),
        bitumen_target=_as_float(bitumen.get("target"), 0.048),
        bitumen_min=_as_float(bitumen.get("min"), 0.03),
        bitumen_max=_as_float(bitumen.get("max"), 0.072),
        step_duration_s=max(step_duration, 0.0),
        fixed_cycle_s=max(fixed_cycle, 0.0),
        bytes_per_slot=bytes_per_slot,
        max_group_size=max_group_size,
        memory_slot_budget=memory_budget,
    )


@dataclass(frozen=True)
class PotJob:
    """One production pot (一锅) awaiting mixed-batch dispatch."""

    pot_id: str
    steps: tuple[Mapping[str, Any], ...]
    mixer_id: str = "MIXER-A1"
    silo_id: str = "SILO-NORTH-01"
    arrival_index: int = 0
    arrival_ts: str | None = None
    priority: int = 0
    recipe_id: str | None = None
    tags: tuple[str, ...] = ()

    @property
    def seq_len(self) -> int:
        """Tensor depth required by the packer: every supplied step slot counts."""
        return len(self.steps)

    @property
    def valid_len(self) -> int:
        """Steps with explicit/implicit valid_mask=True (empty slots excluded)."""
        return sum(1 for step in self.steps if bool(step.get("valid_mask", True)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pot_id": self.pot_id,
            "mixer_id": self.mixer_id,
            "silo_id": self.silo_id,
            "arrival_index": self.arrival_index,
            "arrival_ts": self.arrival_ts,
            "priority": self.priority,
            "recipe_id": self.recipe_id,
            "tags": list(self.tags),
            "seq_len": self.seq_len,
            "valid_len": self.valid_len,
            "steps": [dict(step) for step in self.steps],
        }


@dataclass(frozen=True)
class GroupAssignment:
    """Per-pot grouping decision and the human/auditable reason attached to it."""

    pot_id: str
    group_id: str
    group_position: int
    discharge_seq: int
    reason_code: str
    reason_text: str
    factors: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pot_id": self.pot_id,
            "group_id": self.group_id,
            "group_position": self.group_position,
            "discharge_seq": self.discharge_seq,
            "reason_code": self.reason_code,
            "reason": self.reason_text,
            "factors": dict(self.factors),
        }


@dataclass(frozen=True)
class DispatchGroup:
    """One decided mixed-batch group: member pots, cost model, and group reason."""

    group_id: str
    pot_ids: tuple[str, ...]
    silo_ids: tuple[str, ...]
    discharge_index: int
    max_seq_len: int
    min_seq_len: int
    length_spread: int
    total_steps: int
    slot_count: int
    padded_slots: int
    duration_units: int
    duration_s: float
    intra_wait_s: float
    memory_units: int
    peak_memory_bytes: int
    cross_silo: bool
    reason_code: str
    reason_text: str
    assignments: tuple[GroupAssignment, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "discharge_index": self.discharge_index,
            "pot_ids": list(self.pot_ids),
            "silo_ids": list(self.silo_ids),
            "cross_silo": self.cross_silo,
            "size": len(self.pot_ids),
            "max_seq_len": self.max_seq_len,
            "min_seq_len": self.min_seq_len,
            "length_spread": self.length_spread,
            "total_steps": self.total_steps,
            "slot_count": self.slot_count,
            "padded_slots": self.padded_slots,
            "duration_units": self.duration_units,
            "duration_s": round(self.duration_s, 6),
            "intra_group_wait_s": round(self.intra_wait_s, 6),
            "memory_units": self.memory_units,
            "peak_memory_bytes": self.peak_memory_bytes,
            "reason_code": self.reason_code,
            "reason": self.reason_text,
            "assignments": [a.to_dict() for a in self.assignments],
        }


@dataclass(frozen=True)
class DispatchMetrics:
    """Aggregate cost/memory metrics for a complete dispatch plan."""

    num_pots: int
    num_groups: int
    max_group_size: int
    total_discharge_time_s: float
    makespan_s: float
    total_pot_wait_s: float
    intra_group_wait_s: float
    queue_wait_s: float
    avg_pot_discharge_latency_s: float
    max_intra_wait_s: float
    peak_memory_units: int
    peak_memory_bytes: int
    total_padded_slots: int
    total_slot_count: int
    cross_silo_groups: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "num_pots": self.num_pots,
            "num_groups": self.num_groups,
            "max_group_size": self.max_group_size,
            "total_discharge_time_s": round(self.total_discharge_time_s, 6),
            "makespan_s": round(self.makespan_s, 6),
            "total_pot_wait_s": round(self.total_pot_wait_s, 6),
            "intra_group_wait_s": round(self.intra_group_wait_s, 6),
            "queue_wait_s": round(self.queue_wait_s, 6),
            "avg_pot_discharge_latency_s": round(self.avg_pot_discharge_latency_s, 6),
            "max_intra_wait_s": round(self.max_intra_wait_s, 6),
            "peak_memory_units": self.peak_memory_units,
            "peak_memory_bytes": self.peak_memory_bytes,
            "total_padded_slots": self.total_padded_slots,
            "total_slot_count": self.total_slot_count,
            "cross_silo_groups": self.cross_silo_groups,
        }


@dataclass(frozen=True)
class MetricComparison:
    """Headline metric comparison between the optimized plan and legacy chunking."""

    baseline_strategy: str
    baseline: DispatchMetrics
    optimized: DispatchMetrics
    discharge_time_delta_s: float
    discharge_time_improvement_pct: float
    peak_memory_delta_bytes: int
    peak_memory_improvement_pct: float
    wait_delta_s: float
    both_headline_improved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_strategy": self.baseline_strategy,
            "baseline_metrics": self.baseline.to_dict(),
            "optimized_metrics": self.optimized.to_dict(),
            "discharge_time_delta_s": round(self.discharge_time_delta_s, 6),
            "discharge_time_improvement_pct": round(self.discharge_time_improvement_pct, 4),
            "peak_memory_delta_bytes": self.peak_memory_delta_bytes,
            "peak_memory_improvement_pct": round(self.peak_memory_improvement_pct, 4),
            "total_wait_delta_s": round(self.wait_delta_s, 6),
            "both_headline_improved": self.both_headline_improved,
        }


@dataclass(frozen=True)
class DispatchPlan:
    """A complete, deterministic grouping and discharge-order decision."""

    plan_id: str
    strategy: str
    discharge_order_policy: str
    silo_policy: str
    created_at: str
    pin: ContractPin
    pot_order: tuple[str, ...]
    groups: tuple[DispatchGroup, ...]
    discharge_order: tuple[str, ...]
    metrics: DispatchMetrics
    comparison: MetricComparison | None = None
    options: Mapping[str, Any] = field(default_factory=dict)

    def group_for_pot(self, pot_id: str) -> DispatchGroup | None:
        for group in self.groups:
            if pot_id in group.pot_ids:
                return group
        return None

    def assignment_for_pot(self, pot_id: str) -> GroupAssignment | None:
        for group in self.groups:
            for assignment in group.assignments:
                if assignment.pot_id == pot_id:
                    return assignment
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "strategy": self.strategy,
            "discharge_order_policy": self.discharge_order_policy,
            "silo_policy": self.silo_policy,
            "created_at": self.created_at,
            "contract": self.pin.to_dict(),
            "pot_order": list(self.pot_order),
            "discharge_order": list(self.discharge_order),
            "groups": [g.to_dict() for g in self.groups],
            "metrics": self.metrics.to_dict(),
            "comparison": self.comparison.to_dict() if self.comparison is not None else None,
            "options": dict(self.options),
        }


@dataclass(frozen=True)
class TemperatureReceipt:
    """Per-pot temperature-control receipt with grouping reason and effective contract."""

    receipt_id: str
    run_id: str
    pot_id: str
    mixer_id: str
    silo_id: str
    group_id: str
    group_position: int
    discharge_seq: int
    grouping_reason_code: str
    grouping_reason: str
    grouping_factors: Mapping[str, Any]
    contract_version: int
    config_hash: str
    parameter_fingerprint: str
    feature_names: tuple[str, ...]
    feature_vector: tuple[float, ...]
    single_pot_feature_vector: tuple[float, ...]
    control_metrics: Mapping[str, Any]
    valid_steps: int
    padded_steps: int
    all_masked: bool
    alignment_max_error: float
    alignment_ok: bool
    receipt_digest: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "run_id": self.run_id,
            "pot_id": self.pot_id,
            "mixer_id": self.mixer_id,
            "silo_id": self.silo_id,
            "group_id": self.group_id,
            "group_position": self.group_position,
            "discharge_seq": self.discharge_seq,
            "grouping_reason_code": self.grouping_reason_code,
            "grouping_reason": self.grouping_reason,
            "grouping_factors": dict(self.grouping_factors),
            "contract_version": self.contract_version,
            "config_hash": self.config_hash,
            "parameter_fingerprint": self.parameter_fingerprint,
            "feature_names": list(self.feature_names),
            "feature_vector": list(self.feature_vector),
            "single_pot_feature_vector": list(self.single_pot_feature_vector),
            "control_metrics": dict(self.control_metrics),
            "valid_steps": self.valid_steps,
            "padded_steps": self.padded_steps,
            "all_masked": self.all_masked,
            "alignment_max_error": self.alignment_max_error,
            "alignment_ok": self.alignment_ok,
            "receipt_digest": self.receipt_digest,
            "issued_at": self.issued_at,
        }


@dataclass(frozen=True)
class DispatchRunResult:
    """Plan plus every per-pot receipt and run-level alignment/contract guarantees."""

    run_id: str
    plan: DispatchPlan
    receipts: tuple[TemperatureReceipt, ...]
    alignment_max_error: float
    all_aligned: bool
    contract_versions: tuple[int, ...]
    config_hashes: tuple[str, ...]
    single_contract_per_run: bool
    receipt_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "plan": self.plan.to_dict(),
            "receipts": [r.to_dict() for r in self.receipts],
            "alignment_max_error": self.alignment_max_error,
            "all_aligned": self.all_aligned,
            "contract_versions": list(self.contract_versions),
            "config_hashes": list(self.config_hashes),
            "single_contract_per_run": self.single_contract_per_run,
            "receipt_count": self.receipt_count,
        }
