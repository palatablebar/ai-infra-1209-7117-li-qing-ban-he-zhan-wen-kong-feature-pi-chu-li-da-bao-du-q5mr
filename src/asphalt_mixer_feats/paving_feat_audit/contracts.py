"""Contracts for SHA-256 hash-chained feature auditing and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

GENESIS_CHAIN_HASH = "0" * 64


class AuditChainError(ValueError):
    """Raised when audit chain entries or ledger verification fail."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class AuditLedgerEntry:
    """Single immutable SHA-256 chained audit record for a processed feature frame."""

    seq: int
    event_ts: str
    station_id: str
    mixer_id: str
    config_hash: str
    frame_digest: str
    prev_hash: str
    entry_hash: str
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_ts": self.event_ts,
            "station_id": self.station_id,
            "mixer_id": self.mixer_id,
            "config_hash": self.config_hash,
            "frame_digest": self.frame_digest,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class AuditChainVerification:
    """Result of verifying the SHA-256 hash chain from genesis to tip."""

    valid: bool
    total_entries: int
    tip_hash: str
    broken_seq: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "tip_hash": self.tip_hash,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AuditExportOutcome:
    """Outcome of fsync + os.replace atomic JSON export (or graceful degradation)."""

    exported: bool
    degraded: bool
    export_status: str
    target_path: str
    config_hash: str
    entry_count: int
    tip_hash: str
    error_detail: str | None = None
    fallback_payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "exported": self.exported,
            "degraded": self.degraded,
            "export_status": self.export_status,
            "target_path": self.target_path,
            "config_hash": self.config_hash,
            "entry_count": self.entry_count,
            "tip_hash": self.tip_hash,
            "error_detail": self.error_detail,
        }
        if self.fallback_payload is not None:
            out["fallback_payload"] = self.fallback_payload
        return out
