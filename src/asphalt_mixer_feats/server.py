"""Pure standard-library HTTP JSON API server for asphalt_mixer_feats."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from .aggregate_welford_stat.contracts import WelfordChannelError
from .asphalt_contract_vault.contracts import ContractVaultError
from .asphalt_drift_probe.contracts import DriftProbeError
from .asphalt_stream_guard.contracts import AsphaltStreamError
from .asphalt_wal_db import WalDatabaseError
from .bitumen_schema_bridge.contracts import SchemaBridgeError
from .feat_coordinator import AsphaltFeatCoordinator, CoordinatorRequestError, build_default_coordinator
from .mixer_batch_packer.contracts import BatchPackError
from .mixer_dispatch.contracts import DispatchError
from .paving_feat_audit.contracts import AuditChainError
from .pyrometer_outage_mux.contracts import OutageMuxError

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active contract hash probe"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "POST", "path": "/api/asphalt/extract", "summary": "Causal guard, outage mux, DAG bridge, Welford, and batch pack"},
    {"method": "POST", "path": "/api/asphalt/bridge", "summary": "Bridge v1/v2/v3 schemas and validate DAG acyclicity"},
    {"method": "POST", "path": "/api/asphalt/fallback", "summary": "Three-tier pyrometer/sensor outage priority mux"},
    {"method": "GET", "path": "/api/contract/state", "summary": "Inspect active contract version, revisions, and cache epochs"},
    {"method": "POST", "path": "/api/contract/publish", "summary": "Optimistic-lock publish new contract version"},
    {"method": "POST", "path": "/api/contract/rollback", "summary": "Optimistic-lock rollback contract to target version"},
    {"method": "POST", "path": "/api/eval/drift", "summary": "Offline PSI/JS drift and alert Precision/Recall probe"},
    {"method": "GET", "path": "/api/audit/chain", "summary": "SHA-256 audit hash-chain status and optional atomic JSON export"},
    {"method": "POST", "path": "/api/dispatch/plan", "summary": "Length-aware cross-silo pot grouping and discharge order decision"},
    {"method": "POST", "path": "/api/dispatch/run", "summary": "Pin contract, run aligned per-pot features, emit temperature receipts"},
    {"method": "POST", "path": "/api/dispatch/bench", "summary": "Same-load naive-all-in-one vs dispatched time/peak-memory comparison"},
    {"method": "GET", "path": "/api/dispatch/receipts", "summary": "Query per-pot temperature receipts with grouping reason and effective contract"},
)

DOMAIN_ERRORS = (
    AsphaltStreamError,
    SchemaBridgeError,
    WelfordChannelError,
    OutageMuxError,
    BatchPackError,
    DispatchError,
    ContractVaultError,
    AuditChainError,
    DriftProbeError,
    WalDatabaseError,
    CoordinatorRequestError,
)


def make_handler(coordinator: AsphaltFeatCoordinator) -> type[BaseHTTPRequestHandler]:
    """Build a ThreadingHTTPServer handler bound to an AsphaltFeatCoordinator instance."""

    class AsphaltRequestHandler(BaseHTTPRequestHandler):
        server_version = "AsphaltMixerFeatsHTTP/0.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise CoordinatorRequestError("MISSING_BODY", "Request body is required")
            try:
                content_len = int(raw_len)
            except ValueError as exc:
                raise CoordinatorRequestError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer") from exc
            if content_len <= 0:
                raise CoordinatorRequestError("EMPTY_BODY", "Request body must not be empty")
            raw_bytes = self.rfile.read(content_len)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CoordinatorRequestError("INVALID_JSON", f"Malformed JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise CoordinatorRequestError("INVALID_JSON_OBJECT", "JSON root must be an object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            try:
                if path == "/healthz":
                    state = coordinator.contract_vault.current_state()
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": "asphalt_mixer_feats",
                            "active_version": state.active_version,
                            "config_hash": state.config_hash,
                        },
                    )
                elif path == "/routes":
                    self._send_json(200, {"routes": list(ROUTE_MANIFEST)})
                elif path == "/api/contract/state":
                    self._send_json(200, coordinator.contract_state())
                elif path == "/api/audit/chain":
                    export_arg = query.get("export", [None])[0]
                    self._send_json(200, coordinator.audit_chain(export_path=export_arg))
                elif path == "/api/dispatch/receipts":
                    pot_id = query.get("pot_id", [None])[0]
                    receipt_id = query.get("receipt_id", [None])[0]
                    limit_raw = query.get("limit", ["500"])[0]
                    try:
                        limit = int(limit_raw)
                    except (TypeError, ValueError):
                        raise CoordinatorRequestError("INVALID_LIMIT", "limit must be an integer")
                    self._send_json(
                        200,
                        coordinator.dispatch_receipts(pot_id=pot_id, receipt_id=receipt_id, limit=limit),
                    )
                else:
                    self._send_json(404, {"code": "ROUTE_NOT_FOUND", "error": f"Unknown GET route: {path}"})
            except DOMAIN_ERRORS as exc:
                self._send_json(400, {"code": exc.code, "error": str(exc)})
            except Exception as exc:
                self._send_json(400, {"code": "BAD_REQUEST", "error": str(exc)})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                if path == "/api/asphalt/extract":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.extract_features(body))
                elif path == "/api/asphalt/bridge":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.bridge_schema(body))
                elif path == "/api/asphalt/fallback":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.resolve_outage(body))
                elif path == "/api/contract/publish":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.publish_contract(body))
                elif path == "/api/contract/rollback":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.rollback_contract(body))
                elif path == "/api/eval/drift":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.probe_drift(body))
                elif path == "/api/dispatch/plan":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.plan_dispatch(body))
                elif path == "/api/dispatch/run":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.run_dispatch(body))
                elif path == "/api/dispatch/bench":
                    body = self._read_json_body()
                    self._send_json(200, coordinator.dispatch_benchmark(body))
                else:
                    self._send_json(404, {"code": "ROUTE_NOT_FOUND", "error": f"Unknown POST route: {path}"})
            except DOMAIN_ERRORS as exc:
                self._send_json(400, {"code": exc.code, "error": str(exc)})
            except (ValueError, TypeError, KeyError) as exc:
                self._send_json(400, {"code": "INVALID_REQUEST", "error": str(exc)})

    return AsphaltRequestHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    coordinator: AsphaltFeatCoordinator | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer ready to serve requests."""
    coord = coordinator or build_default_coordinator()
    handler_cls = make_handler(coord)
    return ThreadingHTTPServer((host, port), handler_cls)


def main() -> None:
    parser = argparse.ArgumentParser(description="Asphalt mixer features HTTP JSON API server")
    parser.add_argument("--host", default=os.environ.get("ASPHALT_HTTP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ASPHALT_HTTP_PORT", "8000")))
    args = parser.parse_args()
    server = create_server(host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
