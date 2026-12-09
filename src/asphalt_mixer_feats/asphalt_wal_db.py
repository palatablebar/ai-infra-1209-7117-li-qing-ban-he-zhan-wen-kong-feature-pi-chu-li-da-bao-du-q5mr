"""SQLite WAL database persistence for feature contract versions and SHA-256 audit chains."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping


class WalDatabaseError(RuntimeError):
    """Base error for SQLite WAL persistence failures."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


class StaleContractVersionError(WalDatabaseError):
    """Raised when expected_version does not match active_version in BEGIN IMMEDIATE."""

    def __init__(self, expected_version: int, active_version: int) -> None:
        self.expected_version = expected_version
        self.active_version = active_version
        super().__init__(
            "STALE_CONTRACT_VERSION",
            f"Optimistic lock failed: expected version {expected_version}, active version is {active_version}",
        )


class ContractVersionNotFoundError(WalDatabaseError):
    """Raised when rollback targets a non-existent contract revision."""

    def __init__(self, target_version: int) -> None:
        self.target_version = target_version
        super().__init__(
            "CONTRACT_VERSION_NOT_FOUND",
            f"Target contract version {target_version} does not exist",
        )


def compute_contract_hash(version: int, payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 config_hash from version and contract payload."""
    normalized = dict(payload)
    normalized["version"] = version
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AsphaltWalDb:
    """Thread-safe SQLite WAL store for contract optimistic locking and audit chain persistence."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS contract_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        active_version INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS contract_revisions (
                        version INTEGER PRIMARY KEY,
                        config_hash TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_chain (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_ts TEXT NOT NULL,
                        station_id TEXT NOT NULL,
                        mixer_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        frame_digest TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        entry_hash TEXT NOT NULL,
                        summary_json TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dispatch_receipts (
                        receipt_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        pot_id TEXT NOT NULL,
                        group_id TEXT NOT NULL,
                        contract_version INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        issued_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_dispatch_receipts_pot ON dispatch_receipts(pot_id);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_dispatch_receipts_run ON dispatch_receipts(run_id);"
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def ensure_initialized(self, seed_payload: Mapping[str, Any]) -> dict[str, Any]:
        """Seed initial contract version 1 if contract_state is empty."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM contract_state WHERE id = 1").fetchone()
                if row is not None:
                    conn.execute("COMMIT;")
                    return {
                        "active_version": int(row["active_version"]),
                        "config_hash": str(row["config_hash"]),
                        "updated_at": str(row["updated_at"]),
                        "payload": json.loads(row["payload_json"]),
                    }

                version = int(seed_payload.get("version", 1))
                payload = dict(seed_payload)
                payload["version"] = version
                config_hash = compute_contract_hash(version, payload)
                now = _utc_now_iso()
                payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

                conn.execute(
                    """
                    INSERT INTO contract_revisions (version, config_hash, actor, reason, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (version, config_hash, "system-bootstrap", "initial-seed-contract", now, payload_json),
                )
                conn.execute(
                    """
                    INSERT INTO contract_state (id, active_version, config_hash, updated_at, payload_json)
                    VALUES (1, ?, ?, ?, ?)
                    """,
                    (version, config_hash, now, payload_json),
                )
                conn.execute("COMMIT;")
                return {
                    "active_version": version,
                    "config_hash": config_hash,
                    "updated_at": now,
                    "payload": payload,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_active_contract(self) -> dict[str, Any]:
        """Read current active contract state."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM contract_state WHERE id = 1").fetchone()
            if row is None:
                raise WalDatabaseError("CONTRACT_UNINITIALIZED", "Contract state has not been initialized")
            return {
                "active_version": int(row["active_version"]),
                "config_hash": str(row["config_hash"]),
                "updated_at": str(row["updated_at"]),
                "payload": json.loads(row["payload_json"]),
            }

    def list_revisions(self) -> list[dict[str, Any]]:
        """List all persisted contract revisions in ascending version order."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT version, config_hash, actor, reason, created_at FROM contract_revisions ORDER BY version ASC"
            ).fetchall()
            return [
                {
                    "version": int(r["version"]),
                    "config_hash": str(r["config_hash"]),
                    "actor": str(r["actor"]),
                    "reason": str(r["reason"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def publish_with_optimistic_lock(
        self,
        *,
        expected_version: int,
        new_payload: Mapping[str, Any],
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """Atomically publish a new contract version inside BEGIN IMMEDIATE if expected_version matches."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT active_version FROM contract_state WHERE id = 1").fetchone()
                if row is None:
                    raise WalDatabaseError("CONTRACT_UNINITIALIZED", "Contract state is not initialized")
                active_version = int(row["active_version"])
                if expected_version != active_version:
                    raise StaleContractVersionError(expected_version, active_version)

                next_version = active_version + 1
                payload = dict(new_payload)
                payload["version"] = next_version
                config_hash = compute_contract_hash(next_version, payload)
                now = _utc_now_iso()
                payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

                conn.execute(
                    """
                    INSERT INTO contract_revisions (version, config_hash, actor, reason, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (next_version, config_hash, actor, reason, now, payload_json),
                )
                conn.execute(
                    """
                    UPDATE contract_state
                    SET active_version = ?, config_hash = ?, updated_at = ?, payload_json = ?
                    WHERE id = 1
                    """,
                    (next_version, config_hash, now, payload_json),
                )
                conn.execute("COMMIT;")
                return {
                    "active_version": next_version,
                    "previous_version": active_version,
                    "config_hash": config_hash,
                    "updated_at": now,
                    "payload": payload,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def rollback_with_optimistic_lock(
        self,
        *,
        expected_version: int,
        target_version: int,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """Atomically rollback to target_version by issuing a new monotonic revision under optimistic lock."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                state_row = conn.execute("SELECT active_version FROM contract_state WHERE id = 1").fetchone()
                if state_row is None:
                    raise WalDatabaseError("CONTRACT_UNINITIALIZED", "Contract state is not initialized")
                active_version = int(state_row["active_version"])
                if expected_version != active_version:
                    raise StaleContractVersionError(expected_version, active_version)

                target_row = conn.execute(
                    "SELECT payload_json FROM contract_revisions WHERE version = ?",
                    (target_version,),
                ).fetchone()
                if target_row is None:
                    raise ContractVersionNotFoundError(target_version)

                next_version = active_version + 1
                payload = json.loads(target_row["payload_json"])
                payload["version"] = next_version
                payload["restored_from_version"] = target_version
                config_hash = compute_contract_hash(next_version, payload)
                now = _utc_now_iso()
                payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

                conn.execute(
                    """
                    INSERT INTO contract_revisions (version, config_hash, actor, reason, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (next_version, config_hash, actor, reason, now, payload_json),
                )
                conn.execute(
                    """
                    UPDATE contract_state
                    SET active_version = ?, config_hash = ?, updated_at = ?, payload_json = ?
                    WHERE id = 1
                    """,
                    (next_version, config_hash, now, payload_json),
                )
                conn.execute("COMMIT;")
                return {
                    "active_version": next_version,
                    "previous_version": active_version,
                    "restored_from_version": target_version,
                    "config_hash": config_hash,
                    "updated_at": now,
                    "payload": payload,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def append_audit_entry(
        self,
        *,
        event_ts: str,
        station_id: str,
        mixer_id: str,
        config_hash: str,
        frame_digest: str,
        prev_hash: str,
        entry_hash: str,
        summary: Mapping[str, Any],
    ) -> int:
        """Persist a SHA-256 audit chain row inside a WAL transaction."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO audit_chain (
                        event_ts, station_id, mixer_id, config_hash, frame_digest, prev_hash, entry_hash, summary_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_ts,
                        station_id,
                        mixer_id,
                        config_hash,
                        frame_digest,
                        prev_hash,
                        entry_hash,
                        json.dumps(dict(summary), sort_keys=True, ensure_ascii=False),
                    ),
                )
                conn.execute("COMMIT;")
                return int(cur.lastrowid)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def read_audit_entries(self) -> list[dict[str, Any]]:
        """Read all persisted audit chain rows ordered by seq."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_chain ORDER BY seq ASC").fetchall()
            return [
                {
                    "seq": int(r["seq"]),
                    "event_ts": str(r["event_ts"]),
                    "station_id": str(r["station_id"]),
                    "mixer_id": str(r["mixer_id"]),
                    "config_hash": str(r["config_hash"]),
                    "frame_digest": str(r["frame_digest"]),
                    "prev_hash": str(r["prev_hash"]),
                    "entry_hash": str(r["entry_hash"]),
                    "summary": json.loads(r["summary_json"]),
                }
                for r in rows
            ]

    def get_contract_revision(self, version: int) -> dict[str, Any] | None:
        """Read one persisted contract revision payload/hash by monotonic version."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT version, config_hash, actor, reason, created_at, payload_json "
                "FROM contract_revisions WHERE version = ?",
                (int(version),),
            ).fetchone()
            if row is None:
                return None
            return {
                "version": int(row["version"]),
                "config_hash": str(row["config_hash"]),
                "actor": str(row["actor"]),
                "reason": str(row["reason"]),
                "created_at": str(row["created_at"]),
                "payload": json.loads(row["payload_json"]),
            }

    def append_dispatch_receipt(
        self,
        *,
        receipt_id: str,
        run_id: str,
        pot_id: str,
        group_id: str,
        contract_version: int,
        config_hash: str,
        issued_at: str,
        payload: Mapping[str, Any],
    ) -> None:
        """Persist one temperature-control receipt row (idempotent on receipt_id)."""
        payload_json = json.dumps(dict(payload), sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO dispatch_receipts (
                        receipt_id, run_id, pot_id, group_id, contract_version,
                        config_hash, issued_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        run_id,
                        pot_id,
                        group_id,
                        int(contract_version),
                        config_hash,
                        issued_at,
                        payload_json,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_dispatch_receipts(
        self,
        *,
        pot_id: str | None = None,
        receipt_id: str | None = None,
        run_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Query persisted receipts filtered by pot/receipt/run, newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if pot_id is not None:
            clauses.append("pot_id = ?")
            params.append(str(pot_id))
        if receipt_id is not None:
            clauses.append("receipt_id = ?")
            params.append(str(receipt_id))
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(str(run_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(int(limit), 5000))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT payload_json FROM dispatch_receipts{where} ORDER BY issued_at DESC, rowid DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]
