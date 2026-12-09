"""End-to-end coordinator wiring all eight asphalt mixing station feature subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from .aggregate_welford_stat.service import AggregateWelfordStatService, decimal_reference_stats
from .asphalt_contract_vault.contracts import ContractVaultError
from .asphalt_contract_vault.service import AsphaltContractVaultService
from .asphalt_drift_probe.service import AsphaltDriftProbeService
from .asphalt_stream_guard.contracts import AsphaltStreamError
from .asphalt_stream_guard.service import AsphaltStreamGuardService
from .asphalt_wal_db import AsphaltWalDb
from .bitumen_schema_bridge.contracts import CyclicFeatureGraphError
from .bitumen_schema_bridge.service import BitumenSchemaBridgeService
from .mixer_batch_packer.service import MixerBatchPackerService
from .mixer_dispatch.service import MixerDispatchService
from .paving_feat_audit.service import PavingFeatAuditService
from .pyrometer_outage_mux.service import PyrometerOutageMuxService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class CoordinatorRequestError(ValueError):
    """Raised on invalid coordinator API/CLI payloads so HTTP layer maps cleanly to 400."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


class AsphaltFeatCoordinator:
    """Coordinates stream guard, outage mux, schema bridge, Welford stats, batch packer, vault, audit, and drift."""

    def __init__(
        self,
        *,
        db_path: str | Path,
        contract_path: str | Path,
        seed_path: str | Path,
        audit_export_path: str | Path | None = None,
    ) -> None:
        self.contract_path = Path(contract_path)
        self.seed_path = Path(seed_path)
        self.audit_export_path = Path(audit_export_path) if audit_export_path else Path(db_path).with_name("audit_chain_export.json")

        seed_contract = _load_json(self.contract_path)
        seed_baselines = _load_json(self.seed_path)

        self.wal_db = AsphaltWalDb(db_path)
        initial_state = self.wal_db.ensure_initialized(seed_contract)
        active_payload = initial_state["payload"]
        active_hash = initial_state["config_hash"]

        self.stream_guard = AsphaltStreamGuardService()
        self.welford_stat = AggregateWelfordStatService()
        self.schema_bridge = BitumenSchemaBridgeService(active_payload, active_hash)
        self.outage_mux = PyrometerOutageMuxService(active_payload, active_hash, seed_baselines=seed_baselines)
        self.batch_packer = MixerBatchPackerService(
            nominal_current_a=float(active_payload.get("current_bounds_a", {}).get("target", 148.0))
        )
        self.feat_audit = PavingFeatAuditService(
            initial_config_hash=active_hash,
            station_id=str(active_payload.get("plant_id", "PLANT-WEST-04")),
        )
        persisted_audit = self.wal_db.read_audit_entries()
        if persisted_audit:
            self.feat_audit.load_entries(persisted_audit)

        self.contract_vault = AsphaltContractVaultService(
            self.wal_db,
            seed_contract,
            schema_bridge=self.schema_bridge,
            outage_mux=self.outage_mux,
            feat_audit=self.feat_audit,
        )
        self.dispatch_service = MixerDispatchService(
            vault=self.contract_vault,
            db=self.wal_db,
            station_id=str(active_payload.get("plant_id", "PLANT-WEST-04")),
        )
        # Dispatch runs pin contracts per run; the broadcast only advances the
        # dispatch cache epoch so a long-lived planner never observes a stale hash.
        self.contract_vault.register_listener("mixer_dispatch", self.dispatch_service)
        drift_cfg = active_payload.get("drift_thresholds", {})
        self.drift_probe = AsphaltDriftProbeService(
            psi_warn=float(drift_cfg.get("psi_warn", 0.1)),
            psi_alert=float(drift_cfg.get("psi_alert", 0.25)),
            js_alert=float(drift_cfg.get("js_alert", 0.12)),
            min_bucket_eps=float(drift_cfg.get("min_bucket_eps", 1e-6)),
            ece_bins=int(drift_cfg.get("ece_bins", 5)),
        )

    def _normalize_for_outage_mux(
        self,
        sensors: Mapping[str, Any],
        schema_generation: str,
    ) -> dict[str, Any]:
        """Extract canonical channel values while preserving None on outaged channels."""
        if schema_generation == "v3":
            return dict(sensors)
        if schema_generation == "v2":
            mapped = dict(sensors)
            alias_pairs = (
                ("fines_0075_pct", "agg_0075"),
                ("mid_236_pct", "agg_236"),
                ("coarse_475_pct", "agg_475"),
                ("discharge_temp_c", "ir_temp_c"),
                ("mixer_current_a", "pot_amp"),
            )
            for canonical, legacy in alias_pairs:
                if mapped.get(canonical) is None and mapped.get(legacy) is not None:
                    mapped[canonical] = mapped[legacy]
            if mapped.get("bitumen_ratio") is None and mapped.get("asphalt_pct") is not None:
                mapped["bitumen_ratio"] = round(float(mapped["asphalt_pct"]) / 100.0, 6)
            return mapped
        # v1 bins are decoded by bitumen_schema_bridge; leave explicit None channels for outage mux
        tables = self.contract_vault.current_state().payload.get("v1_bin_tables", {})
        mapped = dict(sensors)
        v1_pairs = (
            ("fines_0075_pct", "fines_band"),
            ("mid_236_pct", "mid_band"),
            ("coarse_475_pct", "coarse_band"),
            ("bitumen_ratio", "bitumen_band"),
            ("discharge_temp_c", "temp_tier"),
            ("mixer_current_a", "current_band"),
        )
        for canonical, bin_key in v1_pairs:
            if mapped.get(canonical) is None and mapped.get(bin_key) is not None:
                code = str(mapped[bin_key]).strip()
                if code in tables.get(bin_key, {}):
                    mapped[canonical] = float(tables[bin_key][code])
        return mapped

    def extract_features(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run full causal guard -> outage mux -> schema DAG bridge -> Welford -> batch pack -> audit."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Payload must be a JSON object")
        frames = payload.get("frames")
        if frames is None and "frame" in payload:
            frames = [payload["frame"]]
        if not isinstance(frames, (list, tuple)) or not frames:
            raise CoordinatorRequestError("MISSING_FRAMES", "frames must be a non-empty list")

        decision_ts = payload.get("decision_ts")
        if not decision_ts:
            raise CoordinatorRequestError("MISSING_DECISION_TS", "decision_ts is required")

        strict_future = bool(payload.get("strict_reject_future_labels", False))
        guarded_batch = self.stream_guard.guard_stream(
            frames,
            decision_ts,
            strict_reject_future_labels=strict_future,
        )

        active_contract = self.contract_vault.current_state()
        extra_candidates = payload.get("outage_candidates") or {}

        processed_frames: list[dict[str, Any]] = []
        sequence_inputs: list[dict[str, Any]] = []

        for frame in guarded_batch.accepted_frames:
            mux_input = self._normalize_for_outage_mux(frame.sensors, frame.schema_generation)
            outage_res = self.outage_mux.resolve_frame(
                mixer_id=frame.mixer_id,
                silo_id=frame.silo_id,
                decision_ts=frame.decision_ts,
                sensors=mux_input,
                extra_candidates=extra_candidates.get(frame.frame_id) if isinstance(extra_candidates, Mapping) else None,
            )

            bridged = self.schema_bridge.bridge_frame(
                frame.frame_id,
                outage_res.resolved_sensors,
                schema_generation="v3",
            )

            welford_summary = None
            if frame.sieve_series_g:
                welford_summary = self.welford_stat.summarize_channel(
                    f"{frame.frame_id}.sieve_series_g",
                    frame.sieve_series_g,
                ).to_dict()

            step_payload = {
                "discharge_temp_c": bridged.all_features["discharge_temp_c"],
                "bitumen_ratio": bridged.all_features["bitumen_ratio"],
                "mixer_current_a": bridged.all_features["mixer_current_a"],
                "fines_0075_pct": bridged.all_features["fines_0075_pct"],
                "valid_mask": True,
            }
            sequence_inputs.append(
                {
                    "sample_id": frame.frame_id,
                    "mixer_id": frame.mixer_id,
                    "steps": [step_payload],
                }
            )

            audit_entry = self.feat_audit.record_frame(
                event_ts=frame.event_ts,
                mixer_id=frame.mixer_id,
                frame_payload=bridged.all_features,
                summary={
                    "frame_id": frame.frame_id,
                    "source_generation": frame.schema_generation,
                    "stripped_future_fields": list(frame.stripped_future_fields),
                },
                config_hash=active_contract.config_hash,
            )
            self.wal_db.append_audit_entry(
                event_ts=audit_entry.event_ts,
                station_id=audit_entry.station_id,
                mixer_id=audit_entry.mixer_id,
                config_hash=audit_entry.config_hash,
                frame_digest=audit_entry.frame_digest,
                prev_hash=audit_entry.prev_hash,
                entry_hash=audit_entry.entry_hash,
                summary=audit_entry.summary,
            )

            processed_frames.append(
                {
                    "frame_id": frame.frame_id,
                    "mixer_id": frame.mixer_id,
                    "silo_id": frame.silo_id,
                    "source_generation": frame.schema_generation,
                    "stripped_future_fields": list(frame.stripped_future_fields),
                    "outage_resolution": outage_res.to_dict(),
                    "bridged_features": bridged.to_dict(),
                    "welford_gradation": welford_summary,
                    "audit_entry_hash": audit_entry.entry_hash,
                }
            )

        batch_packed = None
        if sequence_inputs:
            custom_sequences = payload.get("sequences")
            target_seqs = custom_sequences if isinstance(custom_sequences, list) and custom_sequences else sequence_inputs
            batch_packed = self.batch_packer.pack_batch(target_seqs).to_dict()

        return {
            "active_version": active_contract.active_version,
            "config_hash": active_contract.config_hash,
            "guarded_batch": guarded_batch.to_dict(),
            "processed_frames": processed_frames,
            "packed_batch": batch_packed,
        }

    def bridge_schema(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Bridge a v1/v2/v3 sensor payload and optionally validate custom DAG nodes."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Payload must be a JSON object")
        if "dag_nodes" in payload:
            plan = self.schema_bridge.validate_and_compile_dag(payload["dag_nodes"])
            if "sensors" not in payload:
                return {"dag_plan": plan.to_dict()}

        sensors = payload.get("sensors")
        if not isinstance(sensors, Mapping):
            raise CoordinatorRequestError("MISSING_SENSORS", "sensors mapping is required")
        frame_id = str(payload.get("frame_id") or "BRIDGE-FRAME")
        gen = str(payload.get("schema_generation") or "v3")
        bridged = self.schema_bridge.bridge_frame(frame_id, sensors, schema_generation=gen)
        return bridged.to_dict()

    def resolve_outage(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run 3-tier priority fallback arbitration for outaged pyrometer or load-cell channels."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Payload must be a JSON object")
        mixer_id = str(payload.get("mixer_id") or "").strip()
        silo_id = str(payload.get("silo_id") or "").strip()
        decision_ts = payload.get("decision_ts")
        if not mixer_id or not silo_id or not decision_ts:
            raise CoordinatorRequestError("MISSING_OUTAGE_FIELDS", "mixer_id, silo_id, and decision_ts are required")

        if "field" in payload and "candidates" in payload:
            res = self.outage_mux.resolve_channel(
                mixer_id=mixer_id,
                silo_id=silo_id,
                field=str(payload["field"]),
                decision_ts=decision_ts,
                live_value=payload.get("live_value"),
                candidates=payload["candidates"],
            )
            return {
                "config_hash": self.outage_mux.config_hash,
                "channel": res.to_dict(),
            }

        sensors = payload.get("sensors")
        if not isinstance(sensors, Mapping):
            raise CoordinatorRequestError("MISSING_SENSORS", "sensors or (field + candidates) is required")
        extra = payload.get("extra_candidates")
        return self.outage_mux.resolve_frame(
            mixer_id=mixer_id,
            silo_id=silo_id,
            decision_ts=decision_ts,
            sensors=sensors,
            extra_candidates=extra if isinstance(extra, Mapping) else None,
        ).to_dict()

    def contract_state(self) -> dict[str, Any]:
        """Return active contract version, config_hash, revisions, and downstream cache epochs."""
        snap = self.contract_vault.current_state().to_dict()
        snap["downstream_caches"] = {
            "bitumen_schema_bridge": {
                "config_hash": self.schema_bridge.config_hash,
                "invalidation_count": self.schema_bridge.invalidation_count,
                "cache_size": self.schema_bridge.cache_size,
            },
            "pyrometer_outage_mux": {
                "config_hash": self.outage_mux.config_hash,
                "invalidation_count": self.outage_mux.invalidation_count,
                "cache_size": self.outage_mux.cache_size,
            },
            "paving_feat_audit": {
                "config_hash": self.feat_audit.config_hash,
                "invalidation_count": self.feat_audit.invalidation_count,
                "cache_size": self.feat_audit.cache_size,
            },
        }
        return snap

    def publish_contract(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Publish a new contract version with optimistic version locking."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Payload must be a JSON object")
        if "expected_version" not in payload or "contract_patch" not in payload:
            raise CoordinatorRequestError("MISSING_LOCK_FIELDS", "expected_version and contract_patch are required")
        return self.contract_vault.publish_contract(
            expected_version=payload["expected_version"],
            contract_patch=payload["contract_patch"],
            actor=str(payload.get("actor") or "station-operator"),
            reason=str(payload.get("reason") or "contract-update"),
            replace_full=bool(payload.get("replace_full", False)),
        ).to_dict()

    def rollback_contract(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Rollback active contract to target_version with optimistic version locking."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Payload must be a JSON object")
        if "expected_version" not in payload or "target_version" not in payload:
            raise CoordinatorRequestError("MISSING_ROLLBACK_FIELDS", "expected_version and target_version are required")
        return self.contract_vault.rollback_contract(
            expected_version=payload["expected_version"],
            target_version=payload["target_version"],
            actor=str(payload.get("actor") or "station-operator"),
            reason=str(payload.get("reason") or "contract-rollback"),
        ).to_dict()

    def probe_drift(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate feature distribution drift (PSI/JS) and outage alert Precision/Recall."""
        return self.drift_probe.probe_dataset(payload).to_dict()

    def plan_dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Decide peak mixed-batch grouping, discharge order, and per-pot grouping reasons."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Dispatch payload must be a JSON object")
        return self.dispatch_service.plan_dispatch(payload).to_dict()

    def run_dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Plan, pin one contract per run, compute aligned per-pot features, emit receipts."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Dispatch payload must be a JSON object")
        return self.dispatch_service.run_dispatch(payload).to_dict()

    def dispatch_receipts(
        self,
        *,
        pot_id: str | None = None,
        receipt_id: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Query temperature receipts by pot/receipt id; each carries grouping reason + contract."""
        receipts = self.dispatch_service.query_receipts(pot_id=pot_id, receipt_id=receipt_id, limit=limit)
        return {"count": len(receipts), "receipts": receipts}

    def dispatch_benchmark(self, payload: Mapping[str, Any], *, repeats: int | None = None) -> dict[str, Any]:
        """Compare legacy all-in-one packing vs length-aware dispatch on time and peak memory."""
        if not isinstance(payload, Mapping):
            raise CoordinatorRequestError("INVALID_PAYLOAD", "Dispatch benchmark payload must be a JSON object")
        if repeats is None:
            repeats = int(payload.get("repeats", 50) or 50)
        return self.dispatch_service.benchmark(payload, repeats=int(repeats))

    def audit_chain(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Return SHA-256 hash-chain audit status and optionally perform atomic JSON export."""
        summary = self.feat_audit.build_cached_summary()
        if export_path is not None:
            summary["export_outcome"] = self.feat_audit.export_atomic_json(export_path).to_dict()
        return summary

    def run_demo(self) -> dict[str, Any]:
        """Execute normal end-to-end pipeline over sample_data/."""
        root = _project_root()
        stream_payload = _load_json(root / "sample_data" / "asphalt_sensor_stream.json")
        drift_payload = _load_json(root / "sample_data" / "asphalt_drift_eval.json")
        dispatch_path = root / "sample_data" / "peak_dispatch_jobs.json"
        dispatch_payload = _load_json(dispatch_path) if dispatch_path.exists() else {"pots": []}

        extract_res = self.extract_features(stream_payload)
        drift_res = self.probe_drift(drift_payload)
        audit_res = self.audit_chain(export_path=self.audit_export_path)
        dispatch_res = self.run_dispatch(dispatch_payload) if dispatch_payload.get("pots") else None
        dispatch_bench = self.dispatch_benchmark(dispatch_payload) if dispatch_payload.get("pots") else None
        return {
            "mode": "demo",
            "extract": extract_res,
            "drift": drift_res,
            "audit": {
                "verification": audit_res["verification"],
                "export_outcome": audit_res["export_outcome"],
            },
            "dispatch": dispatch_res,
            "dispatch_benchmark": dispatch_bench,
            "contract": {
                "active_version": self.contract_vault.current_state().active_version,
                "config_hash": self.contract_vault.current_state().config_hash,
            },
        }

    def run_degraded_scenarios(self) -> dict[str, Any]:
        """Execute leakage, outage, cyclic DAG, stale lock, Welford offset, and empty-positive probes."""
        root = _project_root()
        cases = _load_json(root / "sample_data" / "outage_leak_cases.json")
        drift_eval = _load_json(root / "sample_data" / "asphalt_drift_eval.json")

        leak_res = self.extract_features(
            {
                "decision_ts": cases["decision_ts"],
                "frames": cases["leakage_stream"],
            }
        )
        outage_results = [self.resolve_outage(c) for c in cases["outage_cases"]]

        cyclic_error = None
        try:
            self.schema_bridge.validate_and_compile_dag(cases["cyclic_dag_nodes"])
        except CyclicFeatureGraphError as exc:
            cyclic_error = {"code": exc.code, "cycle_path": list(exc.cycle_path), "message": str(exc)}

        welford_res = self.welford_stat.summarize_channel(
            "welford_extreme_series",
            cases["welford_extreme_series"],
        )
        dec_mean, dec_var, dec_std = decimal_reference_stats(cases["welford_extreme_series"])

        stale_error = None
        try:
            self.contract_vault.publish_contract(
                expected_version=999,
                contract_patch={"temp_bounds_c": {"target": 166.0}},
            )
        except ContractVaultError as exc:
            stale_error = {"code": exc.code, "message": str(exc)}

        empty_pos_res = self.drift_probe.evaluate_alert_predictions(drift_eval["empty_positive_bucket"]).to_dict()
        zero_var_drift = self.drift_probe.compute_feature_drift(
            "constant_sieve_channel",
            drift_eval["feature_distributions"]["constant_sieve_channel"]["baseline_values"],
            drift_eval["feature_distributions"]["constant_sieve_channel"]["current_values"],
            edges=drift_eval["feature_distributions"]["constant_sieve_channel"]["edges"],
        ).to_dict()

        return {
            "mode": "degraded",
            "leakage_guard": {
                "rejected_frame_ids": leak_res["guarded_batch"]["rejected_frame_ids"],
                "accepted_count": leak_res["guarded_batch"]["accepted_count"],
                "diagnostics": leak_res["guarded_batch"]["diagnostics"],
            },
            "outage_mux_cases": outage_results,
            "cyclic_dag_rejection": cyclic_error,
            "welford_extreme_check": {
                "welford_mean": welford_res.mean,
                "welford_std": welford_res.population_std,
                "decimal_mean": dec_mean,
                "decimal_std": dec_std,
                "std_abs_error": abs(welford_res.population_std - dec_std),
            },
            "stale_contract_rejection": stale_error,
            "empty_positive_alert_eval": empty_pos_res,
            "zero_variance_drift": zero_var_drift,
        }


def build_default_coordinator(
    *,
    db_path: str | Path | None = None,
    contract_path: str | Path | None = None,
    seed_path: str | Path | None = None,
    audit_export_path: str | Path | None = None,
) -> AsphaltFeatCoordinator:
    """Build coordinator using environment variables or repository default paths."""
    root = _project_root()
    resolved_db = Path(db_path or os.environ.get("ASPHALT_DB_PATH") or (root / "data" / "asphalt_mixer_feats.sqlite3"))
    resolved_contract = Path(
        contract_path or os.environ.get("ASPHALT_CONTRACT_PATH") or (root / "configs" / "asphalt_feature_contract.json")
    )
    resolved_seed = Path(
        seed_path or os.environ.get("ASPHALT_SEED_PATH") or (root / "configs" / "mixer_baseline_seed.json")
    )
    resolved_export = Path(
        audit_export_path
        or os.environ.get("ASPHALT_AUDIT_EXPORT_PATH")
        or (resolved_db.parent / "audit_chain_export.json")
    )
    return AsphaltFeatCoordinator(
        db_path=resolved_db,
        contract_path=resolved_contract,
        seed_path=resolved_seed,
        audit_export_path=resolved_export,
    )
