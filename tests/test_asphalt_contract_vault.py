"""Unit tests for asphalt_contract_vault SQLite WAL optimistic locking and cache invalidation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from asphalt_mixer_feats.asphalt_contract_vault import (
    AsphaltContractVaultService,
    ContractVaultError,
)
from asphalt_mixer_feats.asphalt_wal_db import AsphaltWalDb
from asphalt_mixer_feats.bitumen_schema_bridge import BitumenSchemaBridgeService
from asphalt_mixer_feats.paving_feat_audit import PavingFeatAuditService
from asphalt_mixer_feats.pyrometer_outage_mux import PyrometerOutageMuxService


def _load_configs() -> tuple[dict, dict]:
    root = Path(__file__).resolve().parents[1]
    contract = json.loads((root / "configs" / "asphalt_feature_contract.json").read_text(encoding="utf-8"))
    seed = json.loads((root / "configs" / "mixer_baseline_seed.json").read_text(encoding="utf-8"))
    return contract, seed


class TestAsphaltContractVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "vault_test.sqlite3"
        self.contract, self.seed = _load_configs()
        self.db = AsphaltWalDb(self.db_path)
        init_state = self.db.ensure_initialized(self.contract)
        self.bridge = BitumenSchemaBridgeService(init_state["payload"], init_state["config_hash"])
        self.mux = PyrometerOutageMuxService(init_state["payload"], init_state["config_hash"], seed_baselines=self.seed)
        self.audit = PavingFeatAuditService(init_state["config_hash"])
        self.vault = AsphaltContractVaultService(
            self.db,
            self.contract,
            schema_bridge=self.bridge,
            outage_mux=self.mux,
            feat_audit=self.audit,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_journal_mode_enabled_and_initial_version_is_one(self) -> None:
        state = self.vault.current_state()
        self.assertEqual(state.active_version, 1)
        self.assertEqual(len(state.revisions), 1)
        with self.db._connect() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_stale_expected_version_rejected_without_mutating_state(self) -> None:
        before = self.vault.current_state()
        with self.assertRaises(ContractVaultError) as ctx:
            self.vault.publish_contract(
                expected_version=99,
                contract_patch={"temp_bounds_c": {"target": 175.0}},
            )
        self.assertEqual(ctx.exception.code, "STALE_CONTRACT_VERSION")
        after = self.vault.current_state()
        self.assertEqual(after.active_version, before.active_version)
        self.assertEqual(after.config_hash, before.config_hash)

    def test_publish_broadcasts_config_hash_invalidation_to_three_downstream_caches(self) -> None:
        # Warm all three downstream caches under version 1
        sensors = {
            "fines_0075_pct": 5.8,
            "mid_236_pct": 31.5,
            "coarse_475_pct": 54.2,
            "bitumen_ratio": 0.048,
            "discharge_temp_c": 165.0,
            "mixer_current_a": 148.0,
        }
        self.bridge.bridge_frame("F1", sensors, schema_generation="v3")
        self.mux.resolve_frame(
            mixer_id="MIXER-UNKNOWN",
            silo_id="SILO-UNKNOWN",
            decision_ts="2026-12-06T08:15:00Z",
            sensors={"discharge_temp_c": None},
        )
        self.audit.build_cached_summary()
        self.assertGreater(self.bridge.cache_size, 0)
        self.assertGreater(self.mux.cache_size, 0)
        self.assertGreater(self.audit.cache_size, 0)

        mutated = self.vault.publish_contract(
            expected_version=1,
            contract_patch={
                "temp_bounds_c": {"target": 170.0},
                "outage_policy": {"plant_defaults": {"discharge_temp_c": 170.5}},
            },
            actor="chief-engineer",
            reason="winter-paving-temp-bump",
        )
        self.assertEqual(mutated.active_version, 2)
        self.assertEqual(
            mutated.invalidated_modules,
            ("bitumen_schema_bridge", "paving_feat_audit", "pyrometer_outage_mux"),
        )
        self.assertEqual(self.bridge.cache_size, 0)
        self.assertEqual(self.mux.cache_size, 0)
        self.assertEqual(self.audit.cache_size, 0)
        self.assertEqual(self.bridge.config_hash, mutated.config_hash)
        self.assertEqual(self.mux.config_hash, mutated.config_hash)
        self.assertEqual(self.audit.config_hash, mutated.config_hash)

    def test_rollback_restores_previous_defaults_and_bumps_monotonic_version(self) -> None:
        self.vault.publish_contract(
            expected_version=1,
            contract_patch={"outage_policy": {"plant_defaults": {"discharge_temp_c": 171.0}}},
        )
        rolled = self.vault.rollback_contract(
            expected_version=2,
            target_version=1,
            actor="qa-lead",
            reason="revert-winter-override",
        )
        self.assertEqual(rolled.active_version, 3)
        self.assertEqual(rolled.restored_from_version, 1)
        res = self.mux.resolve_frame(
            mixer_id="MIXER-UNKNOWN",
            silo_id="SILO-UNKNOWN",
            decision_ts="2026-12-06T08:15:00Z",
            sensors={"discharge_temp_c": None},
        )
        self.assertEqual(res.resolved_sensors["discharge_temp_c"], 164.5)

    def test_publish_rejects_cyclic_dag_before_committing_version(self) -> None:
        with self.assertRaises(Exception):
            self.vault.publish_contract(
                expected_version=1,
                contract_patch={
                    "feature_dag": [
                        {"name": "a", "deps": ["b"], "formula": "identity"},
                        {"name": "b", "deps": ["a"], "formula": "identity"},
                    ]
                },
            )
        self.assertEqual(self.vault.current_state().active_version, 1)

    def test_rollback_to_missing_version_raises_error(self) -> None:
        with self.assertRaises(ContractVaultError) as ctx:
            self.vault.rollback_contract(expected_version=1, target_version=404)
        self.assertEqual(ctx.exception.code, "CONTRACT_VERSION_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
