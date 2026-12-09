"""SHA-256 hash-chain audit service with config_hash cache and atomic fsync export."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from .contracts import (
    GENESIS_CHAIN_HASH,
    AuditChainError,
    AuditChainVerification,
    AuditExportOutcome,
    AuditLedgerEntry,
)


def compute_frame_digest(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a feature frame payload."""
    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_entry_hash(
    *,
    seq: int,
    event_ts: str,
    station_id: str,
    mixer_id: str,
    config_hash: str,
    frame_digest: str,
    prev_hash: str,
) -> str:
    material = "|".join(
        (
            str(seq),
            event_ts,
            station_id,
            mixer_id,
            config_hash,
            frame_digest,
            prev_hash,
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class PavingFeatAuditService:
    """Maintains and verifies a SHA-256 chained audit log bound to contract config_hash."""

    def __init__(self, initial_config_hash: str, station_id: str = "PLANT-WEST-04") -> None:
        self._config_hash = initial_config_hash
        self._station_id = station_id
        self._entries: list[AuditLedgerEntry] = []
        self._summary_cache: dict[tuple[str, int], dict[str, Any]] = {}
        self._invalidation_count = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._summary_cache)

    def invalidate_cache(
        self,
        new_config_hash: str,
        new_contract: Mapping[str, Any] | None = None,
    ) -> None:
        """Invalidate cached audit summaries when contract config_hash changes."""
        self._summary_cache.clear()
        self._config_hash = new_config_hash
        if new_contract is not None and new_contract.get("plant_id"):
            self._station_id = str(new_contract["plant_id"])
        self._invalidation_count += 1

    def load_entries(self, entries: Sequence[Mapping[str, Any] | AuditLedgerEntry]) -> None:
        """Replace in-memory mirror from persisted WAL ledger rows."""
        loaded: list[AuditLedgerEntry] = []
        for item in entries:
            if isinstance(item, AuditLedgerEntry):
                loaded.append(item)
            else:
                loaded.append(
                    AuditLedgerEntry(
                        seq=int(item["seq"]),
                        event_ts=str(item["event_ts"]),
                        station_id=str(item["station_id"]),
                        mixer_id=str(item["mixer_id"]),
                        config_hash=str(item["config_hash"]),
                        frame_digest=str(item["frame_digest"]),
                        prev_hash=str(item["prev_hash"]),
                        entry_hash=str(item["entry_hash"]),
                        summary=dict(item.get("summary") or {}),
                    )
                )
        self._entries = loaded
        self._summary_cache.clear()

    def record_frame(
        self,
        *,
        event_ts: str,
        mixer_id: str,
        frame_payload: Mapping[str, Any],
        summary: Mapping[str, Any] | None = None,
        station_id: str | None = None,
        config_hash: str | None = None,
    ) -> AuditLedgerEntry:
        """Append a new SHA-256 hash-chained entry for a processed feature frame."""
        if not event_ts or not mixer_id:
            raise AuditChainError("MISSING_AUDIT_FIELDS", "event_ts and mixer_id are required")
        active_station = station_id or self._station_id
        active_hash = config_hash or self._config_hash
        seq = (self._entries[-1].seq + 1) if self._entries else 1
        prev_hash = self._entries[-1].entry_hash if self._entries else GENESIS_CHAIN_HASH
        frame_digest = compute_frame_digest(frame_payload)
        entry_hash = _compute_entry_hash(
            seq=seq,
            event_ts=event_ts,
            station_id=active_station,
            mixer_id=mixer_id,
            config_hash=active_hash,
            frame_digest=frame_digest,
            prev_hash=prev_hash,
        )
        entry = AuditLedgerEntry(
            seq=seq,
            event_ts=event_ts,
            station_id=active_station,
            mixer_id=mixer_id,
            config_hash=active_hash,
            frame_digest=frame_digest,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            summary=dict(summary or {}),
        )
        self._entries.append(entry)
        return entry

    def verify_chain(self, entries: Sequence[AuditLedgerEntry] | None = None) -> AuditChainVerification:
        """Verify prev_hash linkage and recompute every entry_hash."""
        target = list(entries) if entries is not None else list(self._entries)
        if not target:
            return AuditChainVerification(
                valid=True,
                total_entries=0,
                tip_hash=GENESIS_CHAIN_HASH,
                broken_seq=None,
                reason="EMPTY_LEDGER",
            )

        expected_prev = GENESIS_CHAIN_HASH
        for entry in target:
            if entry.prev_hash != expected_prev:
                return AuditChainVerification(
                    valid=False,
                    total_entries=len(target),
                    tip_hash=target[-1].entry_hash,
                    broken_seq=entry.seq,
                    reason=f"PREV_HASH_MISMATCH_AT_SEQ_{entry.seq}",
                )
            recomputed = _compute_entry_hash(
                seq=entry.seq,
                event_ts=entry.event_ts,
                station_id=entry.station_id,
                mixer_id=entry.mixer_id,
                config_hash=entry.config_hash,
                frame_digest=entry.frame_digest,
                prev_hash=entry.prev_hash,
            )
            if recomputed != entry.entry_hash:
                return AuditChainVerification(
                    valid=False,
                    total_entries=len(target),
                    tip_hash=target[-1].entry_hash,
                    broken_seq=entry.seq,
                    reason=f"ENTRY_HASH_TAMPERED_AT_SEQ_{entry.seq}",
                )
            expected_prev = entry.entry_hash

        return AuditChainVerification(
            valid=True,
            total_entries=len(target),
            tip_hash=target[-1].entry_hash,
            broken_seq=None,
            reason="CHAIN_VERIFIED",
        )

    def build_cached_summary(self) -> dict[str, Any]:
        """Return cached audit ledger summary keyed by (config_hash, entry_count)."""
        key = (self._config_hash, len(self._entries))
        cached = self._summary_cache.get(key)
        if cached is not None:
            return {**cached, "cache_hit": True}

        verification = self.verify_chain()
        summary = {
            "config_hash": self._config_hash,
            "station_id": self._station_id,
            "cache_hit": False,
            "verification": verification.to_dict(),
            "entries": [item.to_dict() for item in self._entries],
        }
        self._summary_cache[key] = summary
        return summary

    def export_atomic_json(self, target_path: str | Path) -> AuditExportOutcome:
        """Export hash-chained audit ledger atomically via fsync + os.replace with degraded fallback."""
        summary = self.build_cached_summary()
        verification = summary["verification"]
        tip_hash = str(verification["tip_hash"])
        dest = Path(target_path)
        payload_bytes = (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

        tmp_path: Path | None = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
            with open(tmp_path, "wb") as fh:
                fh.write(payload_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dest)
            return AuditExportOutcome(
                exported=True,
                degraded=False,
                export_status="EXPORTED_ATOMIC",
                target_path=str(dest),
                config_hash=self._config_hash,
                entry_count=len(self._entries),
                tip_hash=tip_hash,
                error_detail=None,
                fallback_payload=None,
            )
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return AuditExportOutcome(
                exported=False,
                degraded=True,
                export_status="DEGRADED_IN_MEMORY_FALLBACK",
                target_path=str(dest),
                config_hash=self._config_hash,
                entry_count=len(self._entries),
                tip_hash=tip_hash,
                error_detail=f"{type(exc).__name__}: {exc}",
                fallback_payload=summary,
            )
