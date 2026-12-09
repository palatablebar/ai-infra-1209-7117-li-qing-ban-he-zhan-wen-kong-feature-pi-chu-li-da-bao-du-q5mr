"""Dispatch service: contract pinning, grouped aligned computation, and receipt ledger.

The service is the orchestration face of ``mixer_dispatch``:

1. It acquires exactly one immutable :class:`ContractPin` per dispatch run from the
   contract vault / WAL revision store. Concurrent publish or rollback transactions
   after that point cannot affect the run — every group and every pot uses the same
   frozen ``config_hash`` and control parameters.
2. It asks :class:`~mixer_dispatch.planner.DispatchPlanner` for the grouping and
   discharge order.
3. It computes each group with the standard mask-isolated ``MixerBatchPackerService``
   bound to the pinned parameters, and recomputes every pot standalone with the *same*
   packer instance (same contract version) to prove batch/per-pot alignment.
4. It stores one :class:`TemperatureReceipt` per pot (in-memory plus the WAL SQLite
   ``dispatch_receipts`` table) carrying the grouping reason and effective contract.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import tracemalloc
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from asphalt_mixer_feats.mixer_batch_packer.service import FEATURE_NAMES, MixerBatchPackerService

from .contracts import (
    ALIGNMENT_TOLERANCE,
    DispatchError,
    DispatchPlan,
    DispatchRunResult,
    PotJob,
    ContractPin,
    TemperatureReceipt,
    ThermalControlParams,
)
from .planner import DispatchPlanner


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha8(material: str) -> str:
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:8]


def canonical_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ReceiptStore:
    """Thread-safe per-pot receipt index with optional WAL SQLite persistence."""

    def __init__(self, db: Any | None = None) -> None:
        self._db = db
        self._lock = threading.RLock()
        self._receipts: dict[str, TemperatureReceipt] = {}
        self._pot_index: dict[str, list[str]] = {}

    def add(self, receipt: TemperatureReceipt) -> None:
        with self._lock:
            self._receipts[receipt.receipt_id] = receipt
            self._pot_index.setdefault(receipt.pot_id, []).append(receipt.receipt_id)
            if self._db is not None:
                try:
                    self._db.append_dispatch_receipt(
                        receipt_id=receipt.receipt_id,
                        run_id=receipt.run_id,
                        pot_id=receipt.pot_id,
                        group_id=receipt.group_id,
                        contract_version=receipt.contract_version,
                        config_hash=receipt.config_hash,
                        issued_at=receipt.issued_at,
                        payload=receipt.to_dict(),
                    )
                except Exception:
                    # Persistence failure must not lose the in-memory receipt.
                    pass

    def get(self, receipt_id: str) -> TemperatureReceipt | None:
        with self._lock:
            return self._receipts.get(receipt_id)

    def for_pot(self, pot_id: str) -> list[TemperatureReceipt]:
        with self._lock:
            ids = list(self._pot_index.get(pot_id, ()))
            return [self._receipts[rid] for rid in ids if rid in self._receipts]

    def all_receipts(self, limit: int = 500) -> list[TemperatureReceipt]:
        with self._lock:
            values = list(self._receipts.values())
        values.sort(key=lambda r: (r.issued_at, r.receipt_id), reverse=True)
        return values[: max(1, limit)]

    def query_dicts(
        self,
        *,
        pot_id: str | None = None,
        receipt_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Query receipts as JSON dicts, falling back to SQLite for restart durability."""
        with self._lock:
            if receipt_id is not None:
                receipt = self._receipts.get(receipt_id)
                if receipt is not None:
                    return [receipt.to_dict()]
            if pot_id is not None:
                local = [self._receipts[rid].to_dict() for rid in self._pot_index.get(pot_id, ()) if rid in self._receipts]
                if local:
                    local.sort(key=lambda d: d["issued_at"], reverse=True)
                    return local[:limit]
            local_all = [r.to_dict() for r in self._receipts.values()]
        if self._db is not None:
            try:
                return self._db.list_dispatch_receipts(pot_id=pot_id, receipt_id=receipt_id, limit=limit)
            except Exception:
                pass
        if receipt_id is not None:
            return []
        local_all.sort(key=lambda d: d["issued_at"], reverse=True)
        if pot_id is not None:
            local_all = [d for d in local_all if d["pot_id"] == pot_id]
        return local_all[:limit]


def parse_pots_payload(payload: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[PotJob]:
    """Parse a dispatch request body into validated :class:`PotJob` list."""
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, Mapping)):
        raw_pots = list(payload)
        options: dict[str, Any] = {}
    elif isinstance(payload, Mapping):
        raw_pots = payload.get("pots")
        if raw_pots is None:
            raw_pots = payload.get("jobs")
        if raw_pots is None and "pot_id" in payload and "steps" in payload:
            raw_pots = [payload]
        options = dict(payload)
    else:
        raise DispatchError("INVALID_PAYLOAD", "dispatch payload must be an object with 'pots' or a list of pots")

    if not isinstance(raw_pots, (list, tuple)) or not raw_pots:
        raise DispatchError("MISSING_POTS", "payload.pots must be a non-empty list")

    pots: list[PotJob] = []
    for idx, raw in enumerate(raw_pots):
        if not isinstance(raw, Mapping):
            raise DispatchError("INVALID_POT", f"pot at index {idx} must be a mapping")
        pot_id = str(raw.get("pot_id") or raw.get("sample_id") or f"POT-{idx + 1:04d}").strip()
        raw_steps = raw.get("steps")
        if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
            raise DispatchError("EMPTY_STEPS", f"pot '{pot_id}' requires a non-empty steps list")
        steps = tuple(dict(step) if isinstance(step, Mapping) else dict(step) for step in raw_steps)
        tags_raw = raw.get("tags") or ()
        tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, (list, tuple)) else (str(tags_raw),)
        pots.append(
            PotJob(
                pot_id=pot_id,
                steps=steps,
                mixer_id=str(raw.get("mixer_id") or "MIXER-A1").strip(),
                silo_id=str(raw.get("silo_id") or raw.get("silo") or "SILO-NORTH-01").strip(),
                arrival_index=int(raw.get("arrival_index", idx) or idx),
                arrival_ts=(str(raw["arrival_ts"]) if raw.get("arrival_ts") else None),
                priority=int(raw.get("priority", 0) or 0),
                recipe_id=(str(raw["recipe_id"]) if raw.get("recipe_id") else None),
                tags=tags,
            )
        )
    if len({p.pot_id for p in pots}) != len(pots):
        raise DispatchError("DUPLICATE_POT_ID", "pot_id values must be unique within a dispatch run")
    return pots


def _control_metrics(vector: Sequence[float], params: ThermalControlParams) -> dict[str, Any]:
    ema_temp, last_temp, mean_bitumen, peak_current_ratio, fines_std, thermal_delta = vector
    temp_margin = round(last_temp - params.temp_target_c, 8)
    if abs(last_temp - params.temp_target_c) <= params.temp_tolerance_c:
        temp_status = "WITHIN_TOLERANCE"
    elif last_temp < params.temp_target_c:
        temp_status = "BELOW_TARGET"
    else:
        temp_status = "ABOVE_TARGET"
    within_bounds = params.temp_min_c <= last_temp <= params.temp_max_c
    bitumen_deviation = round(mean_bitumen - params.bitumen_target, 8)
    bitumen_status = "IN_RANGE" if params.bitumen_min <= mean_bitumen <= params.bitumen_max else "OUT_OF_RANGE"

    # Contract-bound control action on the EMA temperature (the closed-loop signal).
    ema_margin = ema_temp - params.temp_target_c
    if ema_margin < -params.temp_tolerance_c:
        action = "HEAT_UP"
    elif ema_margin > params.temp_tolerance_c:
        action = "COOL_DOWN"
    else:
        action = "HOLD"

    # Same thermal_margin definition as bitumen_schema_bridge DAG formula.
    thermal_margin_score = round(1.0 - abs(last_temp - params.temp_target_c) / params.temp_tolerance_c, 6)
    return {
        "ema_discharge_temp_c": round(ema_temp, 8),
        "last_discharge_temp_c": round(last_temp, 8),
        "temp_target_c": params.temp_target_c,
        "temp_tolerance_c": params.temp_tolerance_c,
        "temp_margin_to_target_c": temp_margin,
        "thermal_margin_score": thermal_margin_score,
        "temp_status": temp_status,
        "temp_within_physical_bounds": bool(within_bounds),
        "control_action": action,
        "mean_bitumen_ratio": round(mean_bitumen, 8),
        "bitumen_target": params.bitumen_target,
        "bitumen_deviation": bitumen_deviation,
        "bitumen_status": bitumen_status,
        "peak_current_ratio": round(peak_current_ratio, 8),
        "nominal_current_a": params.nominal_current_a,
        "fines_std_pct": round(fines_std, 8),
        "thermal_step_delta_c": round(thermal_delta, 8),
    }


class MixerDispatchService:
    """Plans peak mixed batches, pins contracts, runs aligned features, and keeps receipts."""

    def __init__(
        self,
        *,
        vault: Any | None = None,
        db: Any | None = None,
        planner: DispatchPlanner | None = None,
        station_id: str = "PLANT-WEST-04",
    ) -> None:
        self._vault = vault
        self._db = db
        self.planner = planner or DispatchPlanner()
        self.station_id = station_id
        self.receipt_store = ReceiptStore(db)
        self._lock = threading.RLock()
        self._invalidation_count = 0
        self._active_config_hash: str | None = None

    # ----------------------------------------------------------- contract pin
    def pin_active(self, *, pin_id: str | None = None) -> ContractPin:
        """Snapshot the currently active contract exactly once for a run."""
        if self._vault is None:
            raise DispatchError("CONTRACT_VAULT_UNAVAILABLE", "dispatch service requires a contract vault to pin")
        state = self._vault.current_state()
        return ContractPin(
            pin_id=pin_id or f"PIN-{_sha8(state.config_hash + str(state.active_version) + _utc_now_iso())}",
            contract_version=int(state.active_version),
            config_hash=str(state.config_hash),
            payload=deepcopy(dict(state.payload)),
            pinned_at=_utc_now_iso(),
            source="active",
        )

    def pin_version(self, version: int, *, pin_id: str | None = None) -> ContractPin:
        """Pin a specific historical contract revision from the WAL revision store."""
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise DispatchError("INVALID_CONTRACT_VERSION", f"invalid contract version: {version!r}")
        revision = None
        if self._db is not None:
            revision = self._db.get_contract_revision(version)
        if revision is None and self._vault is not None:
            state = self._vault.current_state()
            if int(state.active_version) == version:
                return self.pin_active(pin_id=pin_id)
        if revision is None:
            raise DispatchError("CONTRACT_VERSION_NOT_FOUND", f"contract version {version} is not available")
        return ContractPin(
            pin_id=pin_id or f"PIN-{_sha8(revision['config_hash'] + str(version))}",
            contract_version=int(revision["version"]),
            config_hash=str(revision["config_hash"]),
            payload=deepcopy(dict(revision["payload"])),
            pinned_at=_utc_now_iso(),
            source="revision",
        )

    def pin_from_request(self, payload: Mapping[str, Any]) -> ContractPin:
        version = payload.get("contract_version")
        if version is not None:
            return self.pin_version(int(version))
        if isinstance(payload.get("contract"), Mapping):
            contract = payload["contract"]
            version = int(contract.get("version", 1))
            config_hash = str(payload.get("config_hash") or "")
            if not config_hash:
                from asphalt_mixer_feats.asphalt_wal_db import compute_contract_hash

                config_hash = compute_contract_hash(version, contract)
            return ContractPin(
                pin_id=f"PIN-{_sha8(config_hash + str(version))}",
                contract_version=version,
                config_hash=config_hash,
                payload=deepcopy(dict(contract)),
                pinned_at=_utc_now_iso(),
                source="explicit",
            )
        return self.pin_active()

    # ------------------------------------------------------------- cache hook
    def invalidate_cache(self, new_config_hash: str, new_contract: Mapping[str, Any] | None = None) -> None:
        """Vault broadcast hook: dispatch decisions are per-run pinned, so only epoch moves."""
        with self._lock:
            self._active_config_hash = new_config_hash
            self._invalidation_count += 1

    @property
    def config_hash(self) -> str | None:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    # ----------------------------------------------------------------- plan
    def plan_dispatch(self, payload: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> DispatchPlan:
        jobs = parse_pots_payload(payload)
        body = payload if isinstance(payload, Mapping) else {}
        pin = self.pin_from_request(body)
        return self._build_plan(jobs, pin, body)

    def _build_plan(self, jobs: Sequence[PotJob], pin: ContractPin, body: Mapping[str, Any]) -> DispatchPlan:
        return self.planner.plan(
            jobs,
            pin,
            strategy=str(body.get("strategy") or "length_aware"),
            discharge_order=body.get("discharge_order"),
            silo_policy=body.get("silo_policy"),
            max_group_size=body.get("max_group_size"),
            memory_slot_budget=body.get("memory_slot_budget"),
            length_tolerance=body.get("length_tolerance"),
            compare_baseline=bool(body.get("compare_baseline", True)),
        )

    # ------------------------------------------------------------------ run
    def run_dispatch(self, payload: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> DispatchRunResult:
        jobs = parse_pots_payload(payload)
        body = payload if isinstance(payload, Mapping) else {}

        # Single pin for the ENTIRE run: this is the contract-version isolation guarantee.
        pin = self.pin_from_request(body)
        params = pin.control_params(body.get("control_overrides") if isinstance(body.get("control_overrides"), Mapping) else None)
        plan = self._build_plan(jobs, pin, body)

        job_by_id = {job.pot_id: job for job in jobs}
        packer = MixerBatchPackerService(ema_alpha=params.ema_alpha, nominal_current_a=params.nominal_current_a)
        run_id = str(body.get("run_id") or f"RUN-{uuid.uuid4().hex[:12]}")
        issued_at = _utc_now_iso()

        receipts: list[TemperatureReceipt] = []
        max_alignment_error = 0.0

        for group in plan.groups:  # already in discharge order (discharge_index)
            group_jobs = [job_by_id[pot_id] for pot_id in group.pot_ids]
            batch_sequences = [self._sequence_mapping(job) for job in group_jobs]
            batch_result = packer.pack_batch(batch_sequences)
            batch_by_id = {out.sample_id: out for out in batch_result.samples}

            for position, job in enumerate(group_jobs, start=1):
                seq_mapping = self._sequence_mapping(job)
                single_out = packer.pack_single(seq_mapping)  # same pin + same packer: 同版逐算
                batch_out = batch_by_id[job.pot_id]

                alignment_error = max(
                    abs(a - b) for a, b in zip(single_out.feature_vector, batch_out.feature_vector)
                )
                max_alignment_error = max(max_alignment_error, alignment_error)
                alignment_ok = alignment_error < ALIGNMENT_TOLERANCE

                assignment = plan.assignment_for_pot(job.pot_id)
                control = _control_metrics(batch_out.feature_vector, params)
                id_material = "|".join(
                    [
                        plan.plan_id,
                        job.pot_id,
                        pin.config_hash,
                        json.dumps(list(batch_out.feature_vector), sort_keys=True),
                    ]
                )
                receipt_id = f"RCP-{_sha8(id_material)}"
                digest_material = {
                    "receipt_id": receipt_id,
                    "run_id": run_id,
                    "pot_id": job.pot_id,
                    "group_id": group.group_id,
                    "contract_version": pin.contract_version,
                    "config_hash": pin.config_hash,
                    "feature_vector": list(batch_out.feature_vector),
                    "alignment_max_error": alignment_error,
                    "grouping_reason_code": assignment.reason_code if assignment else group.reason_code,
                }
                receipt = TemperatureReceipt(
                    receipt_id=receipt_id,
                    run_id=run_id,
                    pot_id=job.pot_id,
                    mixer_id=job.mixer_id,
                    silo_id=job.silo_id,
                    group_id=group.group_id,
                    group_position=position,
                    discharge_seq=assignment.discharge_seq if assignment else 0,
                    grouping_reason_code=assignment.reason_code if assignment else group.reason_code,
                    grouping_reason=assignment.reason_text if assignment else group.reason_text,
                    grouping_factors=dict(assignment.factors) if assignment else {},
                    contract_version=pin.contract_version,
                    config_hash=pin.config_hash,
                    parameter_fingerprint=pin.fingerprint(),
                    feature_names=FEATURE_NAMES,
                    feature_vector=tuple(batch_out.feature_vector),
                    single_pot_feature_vector=tuple(single_out.feature_vector),
                    control_metrics=control,
                    valid_steps=batch_out.valid_steps,
                    padded_steps=batch_out.padded_steps,
                    all_masked=batch_out.all_masked,
                    alignment_max_error=alignment_error,
                    alignment_ok=alignment_ok,
                    receipt_digest=canonical_digest(digest_material),
                    issued_at=issued_at,
                )
                self.receipt_store.add(receipt)
                receipts.append(receipt)

        versions = tuple(sorted({r.contract_version for r in receipts}))
        hashes = tuple(sorted({r.config_hash for r in receipts}))
        result = DispatchRunResult(
            run_id=run_id,
            plan=plan,
            receipts=tuple(receipts),
            alignment_max_error=max_alignment_error,
            all_aligned=all(r.alignment_ok for r in receipts),
            contract_versions=versions,
            config_hashes=hashes,
            single_contract_per_run=len(hashes) == 1 and len(versions) == 1,
            receipt_count=len(receipts),
        )
        return result

    @staticmethod
    def _sequence_mapping(job: PotJob) -> dict[str, Any]:
        return {
            "sample_id": job.pot_id,
            "mixer_id": job.mixer_id,
            "steps": [dict(step) for step in job.steps],
        }

    # ---------------------------------------------------------------- queries
    def query_receipts(
        self,
        *,
        pot_id: str | None = None,
        receipt_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return self.receipt_store.query_dicts(pot_id=pot_id, receipt_id=receipt_id, limit=limit)

    def latest_receipt_for_pot(self, pot_id: str) -> dict[str, Any] | None:
        rows = self.query_receipts(pot_id=pot_id, limit=1)
        return rows[0] if rows else None

    # -------------------------------------------------------------- benchmark
    def benchmark(self, payload: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, repeats: int = 50) -> dict[str, Any]:
        """Compare legacy all-in-one packing against length-aware dispatched groups.

        The cost-model comparison is deterministic and strict; the tracemalloc/timeit
        section measures real stdlib packer behaviour under the same pot load.
        """
        jobs = parse_pots_payload(payload)
        body = payload if isinstance(payload, Mapping) else {}
        pin = self.pin_from_request(body)
        params = pin.control_params(body.get("control_overrides") if isinstance(body.get("control_overrides"), Mapping) else None)
        plan = self._build_plan(jobs, pin, {**body, "compare_baseline": True})
        packer = MixerBatchPackerService(ema_alpha=params.ema_alpha, nominal_current_a=params.nominal_current_a)

        naive_sequences = [self._sequence_mapping(job) for job in jobs]
        job_by_id = {job.pot_id: job for job in jobs}
        group_sequences = [
            [self._sequence_mapping(job_by_id[pid]) for pid in group.pot_ids]
            for group in plan.groups
        ]

        def _run_naive() -> None:
            packer.pack_batch(naive_sequences)

        def _run_dispatched() -> None:
            for seqs in group_sequences:
                packer.pack_batch(seqs)

        repeats = max(1, int(repeats))
        naive_elapsed = time.perf_counter()
        for _ in range(repeats):
            _run_naive()
        naive_total = time.perf_counter() - naive_elapsed

        dispatched_elapsed = time.perf_counter()
        for _ in range(repeats):
            _run_dispatched()
        dispatched_total = time.perf_counter() - dispatched_elapsed

        tracemalloc.start()
        _run_naive()
        _, naive_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        tracemalloc.start()
        _run_dispatched()
        _, dispatched_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        base_metrics = plan.comparison.baseline if plan.comparison is not None else None
        opt_metrics = plan.metrics
        naive_per_call_ms = naive_total / repeats * 1000.0
        dispatched_per_pass_ms = dispatched_total / repeats * 1000.0
        measured_time_improvement_pct = (
            (naive_per_call_ms - dispatched_per_pass_ms) / max(naive_per_call_ms, 1e-12) * 100.0
        )
        measured_mem_reduction_pct = (naive_peak - dispatched_peak) / max(naive_peak, 1) * 100.0

        return {
            "workload": {
                "pot_count": len(jobs),
                "total_steps": sum(j.seq_len for j in jobs),
                "max_seq_len": max(j.seq_len for j in jobs),
                "min_seq_len": min(j.seq_len for j in jobs),
                "length_spread": max(j.seq_len for j in jobs) - min(j.seq_len for j in jobs),
                "silo_count": len({j.silo_id for j in jobs}),
            },
            "contract": pin.to_dict(),
            "strategy": plan.strategy,
            "cost_model": plan.comparison.to_dict() if plan.comparison is not None else None,
            "optimized_metrics": opt_metrics.to_dict(),
            "measured_packer": {
                "repeats": repeats,
                "naive_all_in_one_time_ms_per_call": round(naive_per_call_ms, 6),
                "dispatched_group_time_ms_per_pass": round(dispatched_per_pass_ms, 6),
                "time_improvement_pct": round(measured_time_improvement_pct, 4),
                "naive_tracemalloc_peak_bytes": int(naive_peak),
                "dispatched_tracemalloc_peak_bytes": int(dispatched_peak),
                "peak_memory_reduction_pct": round(measured_mem_reduction_pct, 4),
                "note": "tracemalloc measures Python allocation peaks; the deterministic slot cost model is the authoritative same-load comparison.",
            },
        }
