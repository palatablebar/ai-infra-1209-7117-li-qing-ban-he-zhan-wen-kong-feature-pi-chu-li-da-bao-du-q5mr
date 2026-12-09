"""Optimistic-lock contract lifecycle management and synchronous cache invalidation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from asphalt_mixer_feats.asphalt_wal_db import (
    AsphaltWalDb,
    ContractVersionNotFoundError,
    StaleContractVersionError,
)
from asphalt_mixer_feats.bitumen_schema_bridge.service import BitumenSchemaBridgeService
from asphalt_mixer_feats.paving_feat_audit.service import PavingFeatAuditService
from asphalt_mixer_feats.pyrometer_outage_mux.service import PyrometerOutageMuxService

from .contracts import (
    ContractMutationResult,
    ContractStateSnapshot,
    ContractVaultError,
    DownstreamCacheTarget,
)

REQUIRED_CONTRACT_SECTIONS: tuple[str, ...] = (
    "contract_id",
    "schema_generation",
    "temp_bounds_c",
    "bitumen_ratio_bounds",
    "outage_policy",
    "feature_dag",
)


def _merge_contract_patch(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = deepcopy(dict(base))
    for key, val in patch.items():
        if key in {"version"}:
            continue
        if isinstance(val, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge_contract_patch(merged[key], val)
        else:
            merged[key] = deepcopy(val)
    return merged


class AsphaltContractVaultService:
    """Manages versioned asphalt feature contracts with BEGIN IMMEDIATE optimistic locking."""

    def __init__(
        self,
        db: AsphaltWalDb,
        seed_contract: Mapping[str, Any],
        *,
        schema_bridge: BitumenSchemaBridgeService | None = None,
        outage_mux: PyrometerOutageMuxService | None = None,
        feat_audit: PavingFeatAuditService | None = None,
    ) -> None:
        self._db = db
        self._db.ensure_initialized(seed_contract)
        self._listeners: dict[str, DownstreamCacheTarget] = {}
        if schema_bridge is not None:
            self._listeners["bitumen_schema_bridge"] = schema_bridge
        if outage_mux is not None:
            self._listeners["pyrometer_outage_mux"] = outage_mux
        if feat_audit is not None:
            self._listeners["paving_feat_audit"] = feat_audit

    def register_listener(self, name: str, target: DownstreamCacheTarget) -> None:
        """Attach a downstream cache listener to receive config_hash invalidation broadcasts."""
        if not name or not hasattr(target, "invalidate_cache"):
            raise ContractVaultError("INVALID_LISTENER", "Listener requires a name and invalidate_cache()")
        self._listeners[name] = target

    def current_state(self) -> ContractStateSnapshot:
        """Return active contract version, config_hash, payload, and revision history."""
        state = self._db.get_active_contract()
        revisions = tuple(self._db.list_revisions())
        return ContractStateSnapshot(
            active_version=state["active_version"],
            config_hash=state["config_hash"],
            updated_at=state["updated_at"],
            payload=state["payload"],
            revisions=revisions,
        )

    def _validate_contract_payload(self, payload: Mapping[str, Any]) -> None:
        for section in REQUIRED_CONTRACT_SECTIONS:
            if section not in payload:
                raise ContractVaultError("MISSING_CONTRACT_SECTION", f"Contract missing required section '{section}'")
        defaults = payload.get("outage_policy", {}).get("plant_defaults", {})
        if not isinstance(defaults, Mapping) or "discharge_temp_c" not in defaults:
            raise ContractVaultError("INVALID_OUTAGE_POLICY", "outage_policy.plant_defaults must include discharge_temp_c")
        temp_bounds = payload.get("temp_bounds_c", {})
        if float(temp_bounds.get("min", 0.0)) >= float(temp_bounds.get("max", 0.0)):
            raise ContractVaultError("INVALID_TEMP_BOUNDS", "temp_bounds_c.min must be less than temp_bounds_c.max")

    def _broadcast_invalidation(self, new_hash: str, new_payload: Mapping[str, Any]) -> tuple[str, ...]:
        invalidated: list[str] = []
        for module_name in sorted(self._listeners):
            self._listeners[module_name].invalidate_cache(new_hash, new_payload)
            invalidated.append(module_name)
        return tuple(invalidated)

    def publish_contract(
        self,
        *,
        expected_version: int,
        contract_patch: Mapping[str, Any],
        actor: str = "station-operator",
        reason: str = "contract-update",
        replace_full: bool = False,
    ) -> ContractMutationResult:
        """Publish a new contract revision under optimistic version locking and invalidate caches."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ContractVaultError("INVALID_EXPECTED_VERSION", f"Invalid expected_version: {expected_version!r}")
        if not isinstance(contract_patch, Mapping) or not contract_patch:
            raise ContractVaultError("EMPTY_CONTRACT_PATCH", "contract_patch must be a non-empty mapping")

        current = self._db.get_active_contract()
        candidate_payload = (
            deepcopy(dict(contract_patch))
            if replace_full
            else _merge_contract_patch(current["payload"], contract_patch)
        )
        self._validate_contract_payload(candidate_payload)

        # Pre-validate DAG acyclicity before committing if schema_bridge is attached.
        bridge = self._listeners.get("bitumen_schema_bridge")
        if isinstance(bridge, BitumenSchemaBridgeService):
            bridge.validate_and_compile_dag(
                candidate_payload.get("feature_dag"),
                config_hash="pending-validation",
            )

        try:
            mutated = self._db.publish_with_optimistic_lock(
                expected_version=expected_version,
                new_payload=candidate_payload,
                actor=str(actor).strip() or "station-operator",
                reason=str(reason).strip() or "contract-update",
            )
        except StaleContractVersionError as exc:
            raise ContractVaultError("STALE_CONTRACT_VERSION", str(exc)) from exc

        invalidated = self._broadcast_invalidation(mutated["config_hash"], mutated["payload"])
        return ContractMutationResult(
            action="publish",
            active_version=mutated["active_version"],
            previous_version=mutated["previous_version"],
            config_hash=mutated["config_hash"],
            updated_at=mutated["updated_at"],
            invalidated_modules=invalidated,
        )

    def rollback_contract(
        self,
        *,
        expected_version: int,
        target_version: int,
        actor: str = "station-operator",
        reason: str = "contract-rollback",
    ) -> ContractMutationResult:
        """Rollback active contract to target_version under optimistic lock and invalidate caches."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ContractVaultError("INVALID_EXPECTED_VERSION", f"Invalid expected_version: {expected_version!r}")
        if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1:
            raise ContractVaultError("INVALID_TARGET_VERSION", f"Invalid target_version: {target_version!r}")

        try:
            mutated = self._db.rollback_with_optimistic_lock(
                expected_version=expected_version,
                target_version=target_version,
                actor=str(actor).strip() or "station-operator",
                reason=str(reason).strip() or "contract-rollback",
            )
        except StaleContractVersionError as exc:
            raise ContractVaultError("STALE_CONTRACT_VERSION", str(exc)) from exc
        except ContractVersionNotFoundError as exc:
            raise ContractVaultError("CONTRACT_VERSION_NOT_FOUND", str(exc)) from exc

        invalidated = self._broadcast_invalidation(mutated["config_hash"], mutated["payload"])
        return ContractMutationResult(
            action="rollback",
            active_version=mutated["active_version"],
            previous_version=mutated["previous_version"],
            config_hash=mutated["config_hash"],
            updated_at=mutated["updated_at"],
            invalidated_modules=invalidated,
            restored_from_version=mutated["restored_from_version"],
        )
