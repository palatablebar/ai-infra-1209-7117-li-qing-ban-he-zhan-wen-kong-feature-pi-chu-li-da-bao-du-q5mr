"""Multi-generation schema bridging (v1 bins -> v2/v3 continuous) and DAG cycle checking."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from .contracts import (
    BridgedFeatureFrame,
    CyclicFeatureGraphError,
    DagExecutionPlan,
    FeatureDagNode,
    SchemaBridgeError,
)

BASE_CONTINUOUS_FIELDS: tuple[str, ...] = (
    "fines_0075_pct",
    "mid_236_pct",
    "coarse_475_pct",
    "bitumen_ratio",
    "discharge_temp_c",
    "mixer_current_a",
)


class BitumenSchemaBridgeService:
    """Bridges v1/v2/v3 asphalt schemas, validates DAG acyclicity, and caches per config_hash."""

    def __init__(self, initial_contract: Mapping[str, Any], initial_config_hash: str) -> None:
        self._contract: dict[str, Any] = dict(initial_contract)
        self._config_hash: str = initial_config_hash
        self._dag_cache: dict[str, DagExecutionPlan] = {}
        self._frame_cache: dict[tuple[str, str], BridgedFeatureFrame] = {}
        self._invalidation_count: int = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._frame_cache)

    def invalidate_cache(self, new_config_hash: str, new_contract: Mapping[str, Any] | None = None) -> None:
        """Invalidate cached DAG plans and bridged outputs when contract config_hash changes."""
        self._dag_cache.clear()
        self._frame_cache.clear()
        self._config_hash = new_config_hash
        if new_contract is not None:
            self._contract = dict(new_contract)
        self._invalidation_count += 1

    def validate_and_compile_dag(
        self,
        dag_spec: Sequence[Mapping[str, Any]] | None = None,
        *,
        config_hash: str | None = None,
    ) -> DagExecutionPlan:
        """Validate acyclicity via 3-color DFS and compile deterministic topological order."""
        active_hash = config_hash or self._config_hash
        if dag_spec is None and active_hash in self._dag_cache:
            return self._dag_cache[active_hash]

        raw_nodes = dag_spec if dag_spec is not None else self._contract.get("feature_dag", [])
        if not isinstance(raw_nodes, (list, tuple)) or not raw_nodes:
            raise SchemaBridgeError("EMPTY_FEATURE_DAG", "feature_dag must be a non-empty list")

        nodes_by_name: dict[str, FeatureDagNode] = {}
        for item in raw_nodes:
            if not isinstance(item, Mapping):
                raise SchemaBridgeError("INVALID_DAG_NODE", "Each DAG node must be a mapping")
            name = str(item.get("name") or "").strip()
            if not name:
                raise SchemaBridgeError("INVALID_DAG_NODE", "DAG node requires non-empty 'name'")
            if name in nodes_by_name:
                raise SchemaBridgeError("DUPLICATE_DAG_NODE", f"Duplicate DAG node '{name}'")
            raw_deps = item.get("deps") or []
            if not isinstance(raw_deps, (list, tuple)):
                raise SchemaBridgeError("INVALID_DAG_DEPS", f"Node '{name}' deps must be a list")
            deps = tuple(str(d).strip() for d in raw_deps)
            formula = str(item.get("formula") or "identity").strip()
            nodes_by_name[name] = FeatureDagNode(name=name, deps=deps, formula=formula)

        for node in nodes_by_name.values():
            for dep in node.deps:
                if dep == node.name:
                    raise CyclicFeatureGraphError((node.name, node.name))
                if dep not in nodes_by_name:
                    raise SchemaBridgeError(
                        "UNKNOWN_DAG_DEPENDENCY",
                        f"Feature '{node.name}' depends on undefined node '{dep}'",
                    )

        # 3-color DFS: 0=unvisited, 1=visiting, 2=visited
        color: dict[str, int] = {name: 0 for name in nodes_by_name}
        stack: list[str] = []

        def dfs(curr: str) -> None:
            color[curr] = 1
            stack.append(curr)
            for dep in nodes_by_name[curr].deps:
                state = color[dep]
                if state == 1:
                    idx = stack.index(dep)
                    cycle = tuple(stack[idx:] + [dep])
                    raise CyclicFeatureGraphError(cycle)
                if state == 0:
                    dfs(dep)
            stack.pop()
            color[curr] = 2

        for name in sorted(nodes_by_name):
            if color[name] == 0:
                dfs(name)

        # Deterministic Kahn topological sort from dependency -> consumer
        in_degree: dict[str, int] = {name: len(node.deps) for name, node in nodes_by_name.items()}
        dependents: dict[str, list[str]] = {name: [] for name in nodes_by_name}
        for name, node in nodes_by_name.items():
            for dep in node.deps:
                dependents[dep].append(name)

        ready = deque(sorted(name for name, deg in in_degree.items() if deg == 0))
        topo_order: list[str] = []
        while ready:
            current = ready.popleft()
            topo_order.append(current)
            for child in sorted(dependents[current]):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    ready.append(child)

        if len(topo_order) != len(nodes_by_name):
            raise CyclicFeatureGraphError(tuple(sorted(nodes_by_name)))

        plan = DagExecutionPlan(
            config_hash=active_hash,
            contract_version=int(self._contract.get("version", 1)),
            topo_order=tuple(topo_order),
            nodes_by_name=nodes_by_name,
        )
        if dag_spec is None:
            self._dag_cache[active_hash] = plan
        return plan

    def _decode_v1_bin(self, table_name: str, bin_code: Any, notes: list[str], target_key: str) -> float:
        tables = self._contract.get("v1_bin_tables", {})
        table = tables.get(table_name, {})
        if isinstance(bin_code, (int, float)) and not isinstance(bin_code, bool):
            return float(bin_code)
        code = str(bin_code or "").strip()
        if code not in table:
            raise SchemaBridgeError("UNKNOWN_V1_BIN_CODE", f"Unknown v1 bin '{code}' in table '{table_name}'")
        mapped = float(table[code])
        notes.append(f"v1_bin:{table_name}[{code}]->{target_key}={mapped}")
        return mapped

    def _extract_base_continuous(
        self,
        sensors: Mapping[str, Any],
        generation: str,
        notes: list[str],
    ) -> dict[str, float]:
        defaults = self._contract.get("outage_policy", {}).get("plant_defaults", {})
        base: dict[str, float] = {}

        if generation == "v1":
            mapping_specs = (
                ("fines_0075_pct", "fines_band"),
                ("mid_236_pct", "mid_band"),
                ("coarse_475_pct", "coarse_band"),
                ("bitumen_ratio", "bitumen_band"),
                ("discharge_temp_c", "temp_tier"),
                ("mixer_current_a", "current_band"),
            )
            for canonical, bin_key in mapping_specs:
                if canonical in sensors and sensors[canonical] is not None:
                    base[canonical] = float(sensors[canonical])
                elif bin_key in sensors and sensors[bin_key] is not None:
                    base[canonical] = self._decode_v1_bin(bin_key, sensors[bin_key], notes, canonical)
                else:
                    base[canonical] = float(defaults[canonical])
                    notes.append(f"default_filled:{canonical}")
            return base

        if generation == "v2":
            v2_aliases = {
                "fines_0075_pct": ("fines_0075_pct", "agg_0075"),
                "mid_236_pct": ("mid_236_pct", "agg_236"),
                "coarse_475_pct": ("coarse_475_pct", "agg_475"),
                "discharge_temp_c": ("discharge_temp_c", "ir_temp_c"),
                "mixer_current_a": ("mixer_current_a", "pot_amp"),
            }
            for canonical, keys in v2_aliases.items():
                val = next((sensors.get(k) for k in keys if sensors.get(k) is not None), None)
                if val is None:
                    base[canonical] = float(defaults[canonical])
                    notes.append(f"default_filled:{canonical}")
                else:
                    base[canonical] = float(val)
            if sensors.get("bitumen_ratio") is not None:
                base["bitumen_ratio"] = float(sensors["bitumen_ratio"])
            elif sensors.get("asphalt_pct") is not None:
                # v2 encoded asphalt_pct in percentage points (e.g. 4.92 -> 0.0492)
                base["bitumen_ratio"] = round(float(sensors["asphalt_pct"]) / 100.0, 6)
                notes.append("v2_unit_scale:asphalt_pct->bitumen_ratio")
            else:
                base["bitumen_ratio"] = float(defaults["bitumen_ratio"])
                notes.append("default_filled:bitumen_ratio")
            return base

        # v3 canonical continuous features
        for canonical in BASE_CONTINUOUS_FIELDS:
            raw_val = sensors.get(canonical)
            if raw_val is None:
                base[canonical] = float(defaults[canonical])
                notes.append(f"default_filled:{canonical}")
            else:
                num = float(raw_val)
                if not math.isfinite(num):
                    raise SchemaBridgeError("NON_FINITE_FEATURE", f"Feature '{canonical}' is non-finite")
                base[canonical] = num
        return base

    def _eval_formula(self, node: FeatureDagNode, values: Mapping[str, float]) -> float:
        formula = node.formula
        if formula == "identity":
            return float(values[node.name])
        if formula == "fineness_modulus":
            fines = values["fines_0075_pct"]
            mid = values["mid_236_pct"]
            coarse = values["coarse_475_pct"]
            total = max(fines + mid + coarse, 1e-6)
            return round((3.0 * coarse + 1.6 * mid + 0.4 * fines) / total, 6)
        if formula == "thermal_margin":
            temp = values["discharge_temp_c"]
            bounds = self._contract.get("temp_bounds_c", {})
            target = float(bounds.get("target", 165.0))
            tol = max(float(bounds.get("tolerance", 12.0)), 1e-6)
            return round(1.0 - abs(temp - target) / tol, 6)
        if formula == "viscosity_proxy":
            temp = max(values["discharge_temp_c"], 60.0)
            bitumen = max(values["bitumen_ratio"], 0.01)
            # Higher temperature lowers viscosity; higher bitumen content adjusts film proxy
            return round(math.exp((165.0 - temp) / 45.0) * (0.048 / bitumen), 6)
        if formula == "coating_energy":
            current = values["mixer_current_a"]
            visc = values["viscosity_proxy"]
            fm = values["gradation_fineness_modulus"]
            current_target = max(float(self._contract.get("current_bounds_a", {}).get("target", 148.0)), 1.0)
            return round((current / current_target) * (0.7 + 0.3 * visc) * (0.8 + 0.2 * fm / 2.5), 6)
        if formula == "mix_stability":
            margin = values["thermal_margin_c"]
            energy = values["coating_energy_index"]
            bitumen = values["bitumen_ratio"]
            target_b = float(self._contract.get("bitumen_ratio_bounds", {}).get("target", 0.048))
            bitumen_penalty = abs(bitumen - target_b) / 0.01
            raw_score = 0.5 * margin + 0.35 * (1.0 - abs(energy - 1.0)) + 0.15 * (1.0 - bitumen_penalty)
            return round(max(-1.0, min(1.0, raw_score)), 6)
        raise SchemaBridgeError("UNKNOWN_DAG_FORMULA", f"Unsupported DAG formula '{formula}'")

    def bridge_frame(
        self,
        frame_id: str,
        sensors: Mapping[str, Any],
        schema_generation: str = "v3",
    ) -> BridgedFeatureFrame:
        """Transform a v1/v2/v3 frame to continuous v3 contract and evaluate DAG nodes."""
        gen = schema_generation.strip().lower()
        if gen not in {"v1", "v2", "v3"}:
            raise SchemaBridgeError("UNSUPPORTED_SCHEMA_GEN", f"Unsupported generation: {schema_generation}")

        plan = self.validate_and_compile_dag()
        payload_sig = json.dumps(
            {"frame_id": frame_id, "gen": gen, "sensors": dict(sensors)},
            sort_keys=True,
            ensure_ascii=False,
        )
        cache_key = (
            self._config_hash,
            hashlib.sha256(payload_sig.encode("utf-8")).hexdigest(),
        )
        cached = self._frame_cache.get(cache_key)
        if cached is not None:
            return BridgedFeatureFrame(
                frame_id=cached.frame_id,
                source_generation=cached.source_generation,
                target_generation=cached.target_generation,
                config_hash=cached.config_hash,
                cache_hit=True,
                topo_order=cached.topo_order,
                base_features=dict(cached.base_features),
                derived_features=dict(cached.derived_features),
                all_features=dict(cached.all_features),
                bridge_notes=cached.bridge_notes,
            )

        notes: list[str] = []
        base_features = self._extract_base_continuous(sensors, gen, notes)
        values: dict[str, float] = dict(base_features)
        derived_features: dict[str, float] = {}

        for node_name in plan.topo_order:
            node = plan.nodes_by_name[node_name]
            val = self._eval_formula(node, values)
            values[node_name] = val
            if node.formula != "identity":
                derived_features[node_name] = val

        result = BridgedFeatureFrame(
            frame_id=frame_id,
            source_generation=gen,
            target_generation=str(self._contract.get("schema_generation", "v3")),
            config_hash=self._config_hash,
            cache_hit=False,
            topo_order=plan.topo_order,
            base_features=base_features,
            derived_features=derived_features,
            all_features=values,
            bridge_notes=tuple(notes),
        )
        self._frame_cache[cache_key] = result
        return result
