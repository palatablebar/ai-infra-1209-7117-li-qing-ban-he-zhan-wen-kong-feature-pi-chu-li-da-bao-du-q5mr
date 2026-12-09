"""Contracts for multi-generation asphalt feature schema bridging and DAG validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class SchemaBridgeError(ValueError):
    """Raised when feature schema conversion or formula evaluation fails."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


class CyclicFeatureGraphError(SchemaBridgeError):
    """Raised when a feature dependency graph contains a cycle or self-reference."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        joined = " -> ".join(cycle_path)
        super().__init__("CYCLIC_FEATURE_DEPENDENCY", f"Cyclic feature dependency detected: {joined}")


@dataclass(frozen=True)
class FeatureDagNode:
    """Single node inside the feature transformation DAG."""

    name: str
    deps: tuple[str, ...]
    formula: str = "identity"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "deps": list(self.deps),
            "formula": self.formula,
        }


@dataclass(frozen=True)
class DagExecutionPlan:
    """Topologically sorted DAG bound to a specific contract config_hash."""

    config_hash: str
    contract_version: int
    topo_order: tuple[str, ...]
    nodes_by_name: dict[str, FeatureDagNode]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "contract_version": self.contract_version,
            "topo_order": list(self.topo_order),
            "node_count": len(self.topo_order),
        }


@dataclass(frozen=True)
class BridgedFeatureFrame:
    """Continuous v3 feature frame bridged from v1/v2/v3 sensor inputs."""

    frame_id: str
    source_generation: str
    target_generation: str
    config_hash: str
    cache_hit: bool
    topo_order: tuple[str, ...]
    base_features: dict[str, float]
    derived_features: dict[str, float]
    all_features: dict[str, float]
    bridge_notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "source_generation": self.source_generation,
            "target_generation": self.target_generation,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "topo_order": list(self.topo_order),
            "base_features": dict(self.base_features),
            "derived_features": dict(self.derived_features),
            "all_features": dict(self.all_features),
            "bridge_notes": list(self.bridge_notes),
        }
