"""Tests for peak mixed-batch dispatch: grouping optimization, contract pinning,
batch/per-pot alignment with empty slots and shuffled order, and receipt queries."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from asphalt_mixer_feats.asphalt_contract_vault.service import AsphaltContractVaultService
from asphalt_mixer_feats.asphalt_wal_db import AsphaltWalDb
from asphalt_mixer_feats.cli import main as cli_main
from asphalt_mixer_feats.feat_coordinator import build_default_coordinator
from asphalt_mixer_feats.mixer_dispatch import (
    DispatchError,
    MixerDispatchService,
    DispatchPlanner,
)
from asphalt_mixer_feats.mixer_dispatch.fuzz import run_dispatch_fuzz
from asphalt_mixer_feats.mixer_batch_packer.service import FEATURE_NAMES
from asphalt_mixer_feats.server import create_server

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "configs" / "asphalt_feature_contract.json"
SEED_PATH = ROOT / "configs" / "mixer_baseline_seed.json"
SAMPLE_DISPATCH = ROOT / "sample_data" / "peak_dispatch_jobs.json"


def make_step(t: int, *, masked: bool = False) -> dict:
    if masked:
        return {
            "discharge_temp_c": 9999.0,
            "bitumen_ratio": 9.99,
            "mixer_current_a": 99999.0,
            "fines_0075_pct": 99.0,
            "valid_mask": False,
        }
    return {
        "discharge_temp_c": round(162.0 + 0.9 * t + 0.3 * (t % 3), 3),
        "bitumen_ratio": round(0.0472 + 0.00025 * t, 6),
        "mixer_current_a": round(142.0 + 2.4 * t, 2),
        "fines_0075_pct": round(5.6 + 0.08 * t, 3),
    }


def make_pot(pot_id: str, length: int, silo: str = "SILO-NORTH-01", valid: int | None = None) -> dict:
    valid = length if valid is None else valid
    return {
        "pot_id": pot_id,
        "mixer_id": {"SILO-NORTH-01": "MIXER-A1", "SILO-SOUTH-02": "MIXER-B2", "SILO-EAST-03": "MIXER-C3"}.get(
            silo, "MIXER-A1"
        ),
        "silo_id": silo,
        "arrival_index": 0,
        "steps": [make_step(t, masked=t >= valid) for t in range(length)],
    }


def spread_workload() -> list[dict]:
    """Heterogeneous peak load: big length spread, 3 silos, shuffled arrival, empty tails."""
    spec = [
        ("P01", 2, "N", 2), ("P02", 11, "S", 10), ("P03", 1, "N", 1), ("P04", 9, "E", 9),
        ("P05", 3, "S", 2), ("P06", 12, "N", 11), ("P07", 1, "E", 1), ("P08", 10, "S", 9),
        ("P09", 2, "N", 1), ("P10", 8, "E", 8), ("P11", 1, "S", 1), ("P12", 11, "N", 11),
        ("P13", 4, "E", 3), ("P14", 10, "S", 10),
    ]
    silo_map = {"N": "SILO-NORTH-01", "S": "SILO-SOUTH-02", "E": "SILO-EAST-03"}
    pots = [make_pot(pid, length, silo_map[silo], valid) for pid, length, silo, valid in spec]
    # Deterministic shuffled arrival order (same permutation family as the sample fixture).
    order = [3, 11, 13, 7, 9, 4, 12, 8, 1, 0, 10, 6, 2, 5]
    return [pots[i] for i in order]


def build_service(tmp_dir: Path) -> tuple[MixerDispatchService, AsphaltContractVaultService, AsphaltWalDb]:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    db = AsphaltWalDb(tmp_dir / "dispatch_test.sqlite3")
    db.ensure_initialized(contract)
    vault = AsphaltContractVaultService(db, contract)
    service = MixerDispatchService(vault=vault, db=db)
    return service, vault, db


class TestDispatchPlanning(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.service, _, _ = build_service(self.tmp)
        self.pots = spread_workload()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def plan(self, payload: dict) -> dict:
        return self.service.plan_dispatch(payload).to_dict()

    def test_every_pot_assigned_exactly_once_and_capacity_holds(self) -> None:
        plan = self.plan({"pots": self.pots, "max_group_size": 4})
        assigned = [a["pot_id"] for g in plan["groups"] for a in g["assignments"]]
        self.assertEqual(sorted(assigned), sorted(p["pot_id"] for p in self.pots))
        self.assertEqual(len(assigned), len(self.pots))
        self.assertTrue(all(g["size"] <= 4 for g in plan["groups"]))
        # discharge sequence is a permutation 1..N
        seqs = sorted(a["discharge_seq"] for g in plan["groups"] for a in g["assignments"])
        self.assertEqual(seqs, list(range(1, len(self.pots) + 1)))

    def test_plan_is_deterministic_for_same_input_and_pin(self) -> None:
        p1 = self.plan({"pots": self.pots})
        p2 = self.plan({"pots": [dict(p) for p in self.pots]})
        self.assertEqual(p1["plan_id"], p2["plan_id"])
        self.assertEqual([g["group_id"] for g in p1["groups"]], [g["group_id"] for g in p2["groups"]])

    def test_length_aware_reduces_both_discharge_time_and_peak_memory(self) -> None:
        plan = self.plan({"pots": self.pots, "max_group_size": 4})
        cmp = plan["comparison"]
        self.assertIsNotNone(cmp)
        self.assertTrue(
            cmp["both_headline_improved"],
            msg=f"comparison={json.dumps(cmp, ensure_ascii=False)}",
        )
        self.assertLess(cmp["discharge_time_delta_s"], 0.0)
        self.assertLess(cmp["peak_memory_delta_bytes"], 0)
        base = cmp["baseline_metrics"]
        opt = cmp["optimized_metrics"]
        self.assertLess(opt["makespan_s"], base["makespan_s"])
        self.assertLess(opt["peak_memory_units"], base["peak_memory_units"])
        # The optimizer must actually make length-homogeneous groups (small spread).
        self.assertLessEqual(max(g["length_spread"] for g in plan["groups"]), 6)

    def test_shipped_sample_fixture_meets_dual_improvement(self) -> None:
        payload = json.loads(SAMPLE_DISPATCH.read_text(encoding="utf-8"))
        plan = self.plan(payload)
        self.assertEqual(plan["metrics"]["num_pots"], 14)
        self.assertTrue(plan["comparison"]["both_headline_improved"])
        # Every group carries a Chinese grouping reason and a stable code.
        for group in plan["groups"]:
            self.assertTrue(group["reason_code"])
            self.assertTrue(group["reason"])
            for assignment in group["assignments"]:
                self.assertTrue(assignment["reason_code"])
                self.assertIn("factors", assignment)

    def test_silo_policy_same_never_crosses_silos_cross_allows(self) -> None:
        same = self.plan({"pots": self.pots, "silo_policy": "same", "max_group_size": 4})
        self.assertTrue(all(len(g["silo_ids"]) == 1 for g in same["groups"]))
        assigned_silos = {a["pot_id"]: next(p["silo_id"] for p in self.pots if p["pot_id"] == a["pot_id"])
                          for g in same["groups"] for a in g["assignments"]}
        for g in same["groups"]:
            group_silos = {assigned_silos[a["pot_id"]] for a in g["assignments"]}
            self.assertEqual(len(group_silos), 1)

        cross = self.plan({"pots": self.pots, "silo_policy": "cross", "max_group_size": 4})
        self.assertTrue(any(g["cross_silo"] for g in cross["groups"]))

    def test_arrival_strategy_chunks_preserve_order(self) -> None:
        plan = self.plan({"pots": self.pots, "strategy": "arrival_chunk", "max_group_size": 4})
        ordered_ids = [pid for g in sorted(plan["groups"], key=lambda g: g["discharge_index"]) for pid in g["pot_ids"]]
        self.assertEqual(ordered_ids, [p["pot_id"] for p in self.pots])
        self.assertTrue(all(g["reason_code"] == "ARRIVAL_ORDER_CHUNK" for g in plan["groups"]))

    def test_invalid_payloads_raise_dispatch_error(self) -> None:
        with self.assertRaises(DispatchError) as ctx:
            self.service.plan_dispatch({"pots": []})
        self.assertEqual(ctx.exception.code, "MISSING_POTS")
        with self.assertRaises(DispatchError) as ctx:
            self.service.plan_dispatch({"pots": [{"pot_id": "X", "steps": []}]})
        self.assertEqual(ctx.exception.code, "EMPTY_STEPS")
        dup = [make_pot("DUP", 2), make_pot("DUP", 3)]
        with self.assertRaises(DispatchError) as ctx:
            self.service.run_dispatch({"pots": dup})
        self.assertEqual(ctx.exception.code, "DUPLICATE_POT_ID")
        with self.assertRaises(DispatchError):
            self.service.plan_dispatch({"pots": self.pots, "strategy": "bogus"})


class TestDispatchRunAlignmentReceipts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.service, self.vault, self.db = build_service(self.tmp)
        self.pots = spread_workload()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_run_alignment_empty_slots_and_receipt_content(self) -> None:
        result = self.service.run_dispatch({"pots": self.pots})
        self.assertEqual(result.receipt_count, len(self.pots))
        self.assertTrue(result.all_aligned)
        self.assertLess(result.alignment_max_error, 1e-12)
        self.assertTrue(result.single_contract_per_run)
        self.assertEqual(len(result.config_hashes), 1)

        by_pot = {r.pot_id: r for r in result.receipts}
        for pot in self.pots:
            receipt = by_pot[pot["pot_id"]]
            self.assertTrue(receipt.alignment_ok)
            self.assertLess(receipt.alignment_max_error, 1e-6)
            # Receipt must surface the grouping decision and the effective contract.
            self.assertTrue(receipt.grouping_reason_code)
            self.assertTrue(receipt.grouping_reason)
            self.assertEqual(receipt.contract_version, result.plan.pin.contract_version)
            self.assertEqual(receipt.config_hash, result.plan.pin.config_hash)
            self.assertEqual(len(receipt.feature_vector), 6)
            self.assertEqual(receipt.feature_names, FEATURE_NAMES)
            self.assertTrue(receipt.receipt_digest)
            # Contract-bound temperature control output is present.
            self.assertIn("control_action", receipt.control_metrics)
            self.assertIn("temp_status", receipt.control_metrics)
            self.assertIn("bitumen_status", receipt.control_metrics)
        # The workload includes pots with trailing invalid slots -> padded accounting.
        masked_receipt = by_pot["P02"]  # 11 steps, 10 valid
        self.assertEqual(masked_receipt.valid_steps, 10)
        self.assertGreaterEqual(masked_receipt.padded_steps, 1)

    def test_shuffled_input_order_does_not_change_per_pot_values(self) -> None:
        r1 = self.service.run_dispatch({"pots": self.pots, "run_id": "RUN-ORDER-1"})
        shuffled = list(self.pots)
        shuffled.sort(key=lambda p: (p["silo_id"], -len(p["steps"]), p["pot_id"]))
        r2 = self.service.run_dispatch({"pots": shuffled, "run_id": "RUN-ORDER-2"})
        v1 = {r.pot_id: r.feature_vector for r in r1.receipts}
        v2 = {r.pot_id: r.feature_vector for r in r2.receipts}
        self.assertEqual(set(v1), set(v2))
        for pot_id in v1:
            self.assertEqual(v1[pot_id], v2[pot_id], msg=f"pot {pot_id} differs under reorder")

    def test_contract_version_pin_is_immutable_for_whole_run(self) -> None:
        r1 = self.service.run_dispatch({"pots": self.pots})
        hash_v1 = r1.config_hashes[0]
        vec_v1 = {r.pot_id: r.feature_vector for r in r1.receipts}
        nominal_v1 = r1.receipts[0].control_metrics["nominal_current_a"]
        self.assertEqual(nominal_v1, 148.0)

        # Concurrent-style upgrade: change current target and EMA alpha.
        pub = self.vault.publish_contract(
            expected_version=1,
            contract_patch={
                "current_bounds_a": {"target": 160.0},
                "dispatch_control": {"ema_alpha": 0.5},
            },
            actor="contract-engineer",
            reason="peak-season-oil-ratio-update",
        )
        self.assertEqual(pub.active_version, 2)

        r2 = self.service.run_dispatch({"pots": self.pots})
        self.assertEqual(r2.contract_versions, (2,))
        self.assertEqual(len(r2.config_hashes), 1)
        self.assertNotEqual(r2.config_hashes[0], hash_v1)
        nominal_v2 = r2.receipts[0].control_metrics["nominal_current_a"]
        self.assertEqual(nominal_v2, 160.0)
        vec_v2 = {r.pot_id: r.feature_vector for r in r2.receipts}
        # Contract parameters actually flow into the温控 features (peak_current_ratio).
        self.assertNotEqual(vec_v1["P06"], vec_v2["P06"])

        # Explicit pin back to revision 1 must reproduce the same per-pot numbers.
        r3 = self.service.run_dispatch({"pots": self.pots, "contract_version": 1})
        self.assertEqual(r3.contract_versions, (1,))
        self.assertEqual(r3.config_hashes, (hash_v1,))
        vec_v3 = {r.pot_id: r.feature_vector for r in r3.receipts}
        self.assertEqual(vec_v1, vec_v3)

    def test_rollback_then_run_uses_restored_contract(self) -> None:
        self.vault.publish_contract(
            expected_version=1,
            contract_patch={"temp_bounds_c": {"target": 172.0, "tolerance": 10.0}},
        )
        state = self.vault.current_state()
        rolled = self.vault.rollback_contract(expected_version=state.active_version, target_version=1)
        self.assertEqual(rolled.restored_from_version, 1)
        result = self.service.run_dispatch({"pots": self.pots})
        self.assertEqual(result.contract_versions, (rolled.active_version,))
        # Rollback payload restores temp target 165.
        self.assertEqual(result.receipts[0].control_metrics["temp_target_c"], 165.0)

    def test_receipt_query_by_pot_and_durability_across_service_instances(self) -> None:
        result = self.service.run_dispatch({"pots": self.pots})
        target = result.receipts[3].pot_id
        rows = self.service.query_receipts(pot_id=target)
        self.assertGreaterEqual(len(rows), 1)
        self.assertEqual(rows[0]["pot_id"], target)
        self.assertTrue(rows[0]["grouping_reason"])
        self.assertIn("contract_version", rows[0])
        self.assertIn("config_hash", rows[0])

        receipt_id = result.receipts[0].receipt_id
        one = self.service.query_receipts(receipt_id=receipt_id)
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["receipt_id"], receipt_id)

        # A brand-new service over the same WAL db reads receipts back from SQLite.
        fresh = MixerDispatchService(vault=self.vault, db=self.db)
        rows_db = fresh.query_receipts(pot_id=target)
        self.assertTrue(rows_db)
        self.assertEqual(rows_db[0]["pot_id"], target)

    def test_concurrent_publish_rollback_and_dispatch_never_mixes_contracts(self) -> None:
        stop = threading.Event()
        errors: list[str] = []

        def publisher() -> None:
            patches = [
                {"current_bounds_a": {"target": 150.0}},
                {"current_bounds_a": {"target": 158.0}},
                {"dispatch_control": {"ema_alpha": 0.35}},
            ]
            i = 0
            while not stop.is_set():
                state = self.vault.current_state()
                try:
                    self.vault.publish_contract(
                        expected_version=state.active_version,
                        contract_patch=patches[i % len(patches)],
                        actor="stress-publisher",
                    )
                except Exception:
                    pass
                i += 1

        def rollback() -> None:
            while not stop.is_set():
                state = self.vault.current_state()
                try:
                    self.vault.rollback_contract(
                        expected_version=state.active_version,
                        target_version=1,
                        actor="stress-rollback",
                    )
                except Exception:
                    pass

        def runner(worker: int) -> None:
            try:
                while not stop.is_set():
                    res = self.service.run_dispatch({
                        "pots": self.pots,
                        "max_group_size": 4,
                        "run_id": f"STRESS-{worker}-{threading.get_ident()}",
                    })
                    if not res.single_contract_per_run or not res.all_aligned:
                        errors.append(f"worker {worker}: mixed/unaligned {res.alignment_max_error}")
                    for receipt in res.receipts:
                        rev = self.db.get_contract_revision(receipt.contract_version)
                        if rev is None or rev["config_hash"] != receipt.config_hash:
                            errors.append("receipt pin hash missing from revisions")
            except Exception as exc:  # pragma: no cover
                errors.append(f"runner raised {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=publisher, daemon=True),
                   threading.Thread(target=rollback, daemon=True)]
        threads += [threading.Thread(target=runner, args=(w,), daemon=True) for w in range(3)]
        for t in threads:
            t.start()
        stop.wait(timeout=2.5)
        stop.set()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])

    def test_fuzz_probe_randomized_and_concurrent(self) -> None:
        report = run_dispatch_fuzz(seed=4242, rounds=6, workers=2, stress_seconds=1.0)
        self.assertTrue(report["all_passed"], msg=json.dumps(report["random_failures"], ensure_ascii=False))
        self.assertEqual(report["concurrency"]["stress_error_count"], 0)
        self.assertGreater(report["concurrency"]["dispatch_runs"], 0)


class TestDispatchCliAndHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "cli_http_dispatch.sqlite3"
        self.export_path = self.tmp / "audit_export.json"
        self.base_args = [
            "--db-path", str(self.db_path),
            "--contract-path", str(CONTRACT_PATH),
            "--seed-path", str(SEED_PATH),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_dispatch_plan_run_and_receipts(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(self.base_args + [
                "dispatch", "--action", "plan", "--input", str(SAMPLE_DISPATCH),
            ])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertTrue(plan["comparison"]["both_headline_improved"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(self.base_args + [
                "dispatch", "--action", "run", "--input", str(SAMPLE_DISPATCH),
            ])
        self.assertEqual(rc, 0)
        run = json.loads(buf.getvalue())
        self.assertEqual(run["receipt_count"], 14)
        self.assertTrue(run["all_aligned"])
        target_pot = run["receipts"][0]["pot_id"]

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(self.base_args + [
                "dispatch", "--action", "receipts", "--pot-id", target_pot,
            ])
        self.assertEqual(rc, 0)
        query = json.loads(buf.getvalue())
        self.assertGreaterEqual(query["count"], 1)
        self.assertEqual(query["receipts"][0]["pot_id"], target_pot)
        self.assertTrue(query["receipts"][0]["grouping_reason"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(self.base_args + ["bench", "--input", str(SAMPLE_DISPATCH), "--repeats", "20"])
        self.assertEqual(rc, 0)
        bench = json.loads(buf.getvalue())
        self.assertTrue(bench["cost_model"]["both_headline_improved"])

    def test_http_dispatch_routes(self) -> None:
        coord = build_default_coordinator(
            db_path=self.db_path,
            contract_path=CONTRACT_PATH,
            seed_path=SEED_PATH,
            audit_export_path=self.export_path,
        )
        server = create_server(host="127.0.0.1", port=0, coordinator=coord)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def req(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                headers = {"Content-Type": "application/json"} if payload is not None else {}
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
                )
                try:
                    with urllib.request.urlopen(request, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            status, routes = req("GET", "/routes")
            self.assertEqual(status, 200)
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/dispatch/run", paths)
            self.assertIn("/api/dispatch/plan", paths)
            self.assertIn("/api/dispatch/bench", paths)
            self.assertIn("/api/dispatch/receipts", paths)
            self.assertGreaterEqual(len(routes["routes"]), 14)

            payload = json.loads(SAMPLE_DISPATCH.read_text(encoding="utf-8"))
            status, plan = req("POST", "/api/dispatch/plan", payload)
            self.assertEqual(status, 200, plan)
            self.assertTrue(plan["comparison"]["both_headline_improved"])

            status, run = req("POST", "/api/dispatch/run", payload)
            self.assertEqual(status, 200, run)
            self.assertTrue(run["all_aligned"])
            self.assertEqual(run["receipt_count"], 14)
            target = run["receipts"][-1]["pot_id"]

            status, queried = req("GET", f"/api/dispatch/receipts?pot_id={target}")
            self.assertEqual(status, 200, queried)
            self.assertGreaterEqual(queried["count"], 1)
            self.assertEqual(queried["receipts"][0]["pot_id"], target)
            self.assertTrue(queried["receipts"][0]["grouping_reason_code"])
            self.assertIn("config_hash", queried["receipts"][0])

            status, bad = req("POST", "/api/dispatch/run", {"pots": []})
            self.assertEqual(status, 400)
            self.assertEqual(bad["code"], "MISSING_POTS")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
