"""Unit tests for paving_feat_audit SHA-256 hash chain and atomic export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from asphalt_mixer_feats.paving_feat_audit import (
    GENESIS_CHAIN_HASH,
    AuditChainError,
    AuditLedgerEntry,
    PavingFeatAuditService,
)


class TestPavingFeatAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.audit = PavingFeatAuditService(initial_config_hash="hash-v1", station_id="PLANT-WEST-04")

    def test_sha256_hash_chain_links_genesis_to_latest_entry(self) -> None:
        e1 = self.audit.record_frame(
            event_ts="2026-12-06T08:13:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 165.0},
        )
        e2 = self.audit.record_frame(
            event_ts="2026-12-06T08:14:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 166.1},
        )
        self.assertEqual(e1.prev_hash, GENESIS_CHAIN_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        ver = self.audit.verify_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.total_entries, 2)
        self.assertEqual(ver.tip_hash, e2.entry_hash)

    def test_tampered_entry_digest_detected_at_exact_sequence(self) -> None:
        e1 = self.audit.record_frame(
            event_ts="2026-12-06T08:13:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 165.0},
        )
        e2 = self.audit.record_frame(
            event_ts="2026-12-06T08:14:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 166.1},
        )
        tampered_e2 = AuditLedgerEntry(
            seq=e2.seq,
            event_ts=e2.event_ts,
            station_id=e2.station_id,
            mixer_id=e2.mixer_id,
            config_hash=e2.config_hash,
            frame_digest="f" * 64,
            prev_hash=e2.prev_hash,
            entry_hash=e2.entry_hash,
            summary=e2.summary,
        )
        ver = self.audit.verify_chain([e1, tampered_e2])
        self.assertFalse(ver.valid)
        self.assertEqual(ver.broken_seq, 2)
        self.assertIn("TAMPERED", ver.reason)

    def test_atomic_json_export_writes_valid_payload_and_cleans_temp_file(self) -> None:
        self.audit.record_frame(
            event_ts="2026-12-06T08:14:00Z",
            mixer_id="MIXER-B2",
            frame_payload={"bitumen_ratio": 0.048},
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "exports" / "audit_chain.json"
            outcome = self.audit.export_atomic_json(target)
            self.assertTrue(outcome.exported)
            self.assertFalse(outcome.degraded)
            self.assertEqual(outcome.export_status, "EXPORTED_ATOMIC")
            self.assertTrue(target.is_file())
            parsed = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(parsed["verification"]["total_entries"], 1)
            leftovers = [p.name for p in target.parent.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_unwritable_parent_file_path_triggers_degraded_in_memory_fallback(self) -> None:
        self.audit.record_frame(
            event_ts="2026-12-06T08:14:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 164.2},
        )
        with tempfile.TemporaryDirectory() as tmp:
            blocker_file = Path(tmp) / "not_a_directory"
            blocker_file.write_text("file-blocker", encoding="utf-8")
            impossible_target = blocker_file / "audit_chain.json"
            outcome = self.audit.export_atomic_json(impossible_target)
            self.assertFalse(outcome.exported)
            self.assertTrue(outcome.degraded)
            self.assertEqual(outcome.export_status, "DEGRADED_IN_MEMORY_FALLBACK")
            self.assertIsNotNone(outcome.fallback_payload)
            self.assertEqual(outcome.fallback_payload["verification"]["total_entries"], 1)

    def test_summary_cache_hits_and_invalidates_on_config_hash_update(self) -> None:
        self.audit.record_frame(
            event_ts="2026-12-06T08:14:00Z",
            mixer_id="MIXER-A1",
            frame_payload={"discharge_temp_c": 165.0},
        )
        first = self.audit.build_cached_summary()
        second = self.audit.build_cached_summary()
        self.assertFalse(first["cache_hit"])
        self.assertTrue(second["cache_hit"])

        self.audit.invalidate_cache("hash-v2")
        self.assertEqual(self.audit.cache_size, 0)
        third = self.audit.build_cached_summary()
        self.assertFalse(third["cache_hit"])
        self.assertEqual(third["config_hash"], "hash-v2")

    def test_missing_audit_fields_raises_error(self) -> None:
        with self.assertRaises(AuditChainError):
            self.audit.record_frame(event_ts="", mixer_id="MIXER-A1", frame_payload={})


if __name__ == "__main__":
    unittest.main()
