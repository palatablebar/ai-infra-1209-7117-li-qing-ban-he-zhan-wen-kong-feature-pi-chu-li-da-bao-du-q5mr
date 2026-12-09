"""Contracts for contract versioning, optimistic locking, and downstream cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol


class DownstreamCacheTarget(Protocol):
    """Protocol implemented by downstream modules bound to contract config_hash."""

    def invalidate_cache(
        self,
        new_config_hash: str,
        new_contract: Mapping[str, Any] | None = None,
    ) -> None:
        ...


class ContractVaultError(ValueError):
    """Raised when contract payload, version lock, or rollback parameters are invalid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class ContractStateSnapshot:
    """Current active contract version and config_hash snapshot."""

    active_version: int
    config_hash: str
    updated_at: str
    payload: dict[str, Any]
    revisions: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_version": self.active_version,
            "config_hash": self.config_hash,
            "updated_at": self.updated_at,
            "payload": dict(self.payload),
            "revisions": [dict(r) for r in self.revisions],
        }


@dataclass(frozen=True)
class ContractMutationResult:
    """Result of publishing or rolling back a feature contract with cache broadcast status."""

    action: str
    active_version: int
    previous_version: int
    config_hash: str
    updated_at: str
    invalidated_modules: tuple[str, ...]
    restored_from_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "action": self.action,
            "active_version": self.active_version,
            "previous_version": self.previous_version,
            "config_hash": self.config_hash,
            "updated_at": self.updated_at,
            "invalidated_modules": list(self.invalidated_modules),
        }
        if self.restored_from_version is not None:
            out["restored_from_version"] = self.restored_from_version
        return out
