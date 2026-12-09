"""End-to-end integration tests covering Coordinator, CLI subcommands, and HTTP JSON API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from asphalt_mixer_feats.cli import main as cli_main
from asphalt_mixer_feats.feat_coordinator import build_default_coordinator
from asphalt_mixer_feats.server import create_server


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_dir = Path(self._tmp.name)
        root = _project_root()
        self.db_path = tmp_dir / "e2e_asphalt.sqlite3"
        self.export_path = tmp_dir / "e2e_audit_export.json"
        self.contract_path = root / "configs" / "asphalt_feature_contract.json"
        self.seed_path = root / "configs" / "mixer_baseline_seed.json"
        self.coord = build_default_coordinator(
            db_path=self.db_path,
            contract_path=self.contract_path,
            seed_path=self.seed_path,
            audit_export_path=self.export_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_end_to_end_demo_and_degraded_pipeline_via_coordinator(self) -> None:
        demo_out = self.coord.run_demo()
        self.assertEqual(demo_out["mode"], "demo")
        self.assertEqual(len(demo_out["extract"]["processed_frames"]), 3)
        self.assertTrue(demo_out["audit"]["verification"]["valid"])
        self.assertTrue(demo_out["audit"]["export_outcome"]["exported"])

        degraded_out = self.coord.run_degraded_scenarios()
        self.assertEqual(degraded_out["mode"], "degraded")
        self.assertIn("LEAK-FUTURE-TS", degraded_out["leakage_guard"]["rejected_frame_ids"])
        self.assertEqual(degraded_out["cyclic_dag_rejection"]["code"], "CYCLIC_FEATURE_DEPENDENCY")
        self.assertLess(degraded_out["welford_extreme_check"]["std_abs_error"], 1e-8)
        self.assertEqual(degraded_out["stale_contract_rejection"]["code"], "STALE_CONTRACT_VERSION")
        self.assertTrue(degraded_out["empty_positive_alert_eval"]["empty_positive_set"])

    def test_cli_subcommands_demo_degraded_contract_and_probe(self) -> None:
        base_args = [
            "--db-path", str(self.db_path),
            "--contract-path", str(self.contract_path),
            "--seed-path", str(self.seed_path),
        ]
        self.assertEqual(cli_main(base_args + ["demo"]), 0)
        self.assertEqual(cli_main(base_args + ["degraded"]), 0)
        self.assertEqual(cli_main(base_args + ["contract", "--action", "state"]), 0)
        self.assertEqual(cli_main(base_args + ["probe"]), 0)

    def test_http_server_routes_happy_paths_and_contract_lifecycle(self) -> None:
        server = create_server(host="127.0.0.1", port=0, coordinator=self.coord)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def _req(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                headers = {"Content-Type": "application/json"} if payload is not None else {}
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            status, health = _req("GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")

            status, routes = _req("GET", "/routes")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            stream_data = json.loads((_project_root() / "sample_data" / "asphalt_sensor_stream.json").read_text(encoding="utf-8"))
            status, extracted = _req("POST", "/api/asphalt/extract", stream_data)
            self.assertEqual(status, 200)
            self.assertEqual(len(extracted["processed_frames"]), 3)

            status, bridged = _req("POST", "/api/asphalt/bridge", {
                "frame_id": "HTTP-V1",
                "schema_generation": "v1",
                "sensors": {"temp_tier": "T_OPT", "bitumen_band": "B_OPT", "fines_band": "F_OPT", "mid_band": "M_OPT", "coarse_band": "C_OPT", "current_band": "I_NOMINAL"},
            })
            self.assertEqual(status, 200)
            self.assertEqual(bridged["base_features"]["discharge_temp_c"], 165.0)

            status, fallback = _req("POST", "/api/asphalt/fallback", {
                "mixer_id": "MIXER-C9",
                "silo_id": "SILO-UNKNOWN",
                "decision_ts": "2026-12-06T08:15:00Z",
                "field": "discharge_temp_c",
                "candidates": [],
            })
            self.assertEqual(status, 200)
            self.assertEqual(fallback["channel"]["winning_source"], "plant_global_default")

            status, pub = _req("POST", "/api/contract/publish", {
                "expected_version": 1,
                "contract_patch": {"outage_policy": {"plant_defaults": {"discharge_temp_c": 168.0}}},
            })
            self.assertEqual(status, 200)
            self.assertEqual(pub["active_version"], 2)

            status, state = _req("GET", "/api/contract/state")
            self.assertEqual(status, 200)
            self.assertEqual(state["active_version"], 2)

            status, rolled = _req("POST", "/api/contract/rollback", {"expected_version": 2, "target_version": 1})
            self.assertEqual(status, 200)
            self.assertEqual(rolled["active_version"], 3)

            drift_data = json.loads((_project_root() / "sample_data" / "asphalt_drift_eval.json").read_text(encoding="utf-8"))
            status, drift_res = _req("POST", "/api/eval/drift", drift_data)
            self.assertEqual(status, 200)
            self.assertIn("discharge_temp_c", drift_res["feature_drifts"])

            status, chain = _req("GET", "/api/audit/chain")
            self.assertEqual(status, 200)
            self.assertTrue(chain["verification"]["valid"])

            # Illegal requests return HTTP 400 JSON
            status, err_stale = _req("POST", "/api/contract/publish", {
                "expected_version": 1,
                "contract_patch": {"temp_bounds_c": {"target": 160.0}},
            })
            self.assertEqual(status, 400)
            self.assertEqual(err_stale["code"], "STALE_CONTRACT_VERSION")

            status, err_cycle = _req("POST", "/api/asphalt/bridge", {
                "dag_nodes": [
                    {"name": "x", "deps": ["y"], "formula": "identity"},
                    {"name": "y", "deps": ["x"], "formula": "identity"},
                ],
            })
            self.assertEqual(status, 400)
            self.assertEqual(err_cycle["code"], "CYCLIC_FEATURE_DEPENDENCY")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_server_rejects_malformed_json_with_400(self) -> None:
        server = create_server(host="127.0.0.1", port=0, coordinator=self.coord)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/asphalt/extract",
                data=b"{bad-json",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(body["code"], "INVALID_JSON")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
