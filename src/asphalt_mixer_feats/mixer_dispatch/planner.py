"""Length-aware mixed-batch planner: decide which pots group together and discharge order.

Cost model (mirrors ``mixer_batch_packer`` tensor layout exactly):

* pot ``i`` has sequence depth ``L_i = len(steps)`` (every supplied slot, including
  in-sequence ``valid_mask=False`` slots, occupies a tensor position);
* group ``g`` with members ``G_g`` packs to depth ``T_g = max L_i`` and
  ``n_g = |G_g|`` rows, so its padded slot count is ``S_g = n_g * T_g`` and the
  peak-memory signal is ``max_g S_g`` (times a per-slot byte estimate);
* the group discharge barrier lasts ``D_g = fixed_cycle_s + step_duration_s * T_g``
  (the longest pot sets the pace; shorter pots wait ``step_duration_s*(T_g-L_i)``);
* groups discharge sequentially in the chosen order, so plan makespan is ``Σ D_g``.

The default ``length_aware`` strategy evaluates a deterministic family of
length-homogeneous / memory-budgeted partitions and selects a candidate that
Pareto-improves the legacy arrival-order chunking on both headline metrics
(discharge time and peak memory) whenever such a partition exists.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .contracts import (
    DEFAULT_MAX_GROUP_SIZE,
    DISCHARGE_ORDERS,
    SILO_POLICIES,
    DispatchError,
    DispatchGroup,
    DispatchMetrics,
    DispatchPlan,
    GroupAssignment,
    MetricComparison,
    PotJob,
    ThermalControlParams,
    REASON_ARRIVAL_CHUNK,
    REASON_CAPACITY_FILL,
    REASON_CROSS_SILO_FILL,
    REASON_LENGTH_MATCH,
    REASON_MEMORY_SPLIT,
    REASON_SILO_AFFINITY,
    REASON_SOLO_LONG,
    REASON_SOLO_RESIDUAL,
)

REASON_SINGLE_BATCH = "SINGLE_GIANT_BATCH"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stable_hash(material: str, prefix: str = "") -> str:
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}{digest}"


class RawGroup:
    """A candidate partition group tagged with why the partitioner closed it."""

    __slots__ = ("members", "closure")

    def __init__(self, members: list[PotJob], closure: str) -> None:
        self.members = members
        self.closure = closure


def _pot_sort_key(pot: PotJob) -> tuple[int, str]:
    return (-pot.seq_len, pot.pot_id)


class DispatchPlanner:
    """Stateless deterministic planner; all cost parameters come from the pinned contract."""

    def __init__(
        self,
        *,
        max_group_size: int | None = None,
        silo_policy: str = "cross",
        discharge_order: str = "shortest_first",
        length_tolerance: int | None = None,
        search_candidates: bool = True,
    ) -> None:
        self.max_group_size = max_group_size
        self.silo_policy = silo_policy
        self.discharge_order = discharge_order
        self.length_tolerance = length_tolerance
        self.search_candidates = search_candidates

    # ------------------------------------------------------------------ options
    def _resolve(
        self,
        params: ThermalControlParams,
        *,
        max_group_size: int | None,
        silo_policy: str | None,
        discharge_order: str | None,
        memory_slot_budget: int | None,
        length_tolerance: int | None,
    ) -> dict[str, Any]:
        k = int(max_group_size if max_group_size is not None else (self.max_group_size or params.max_group_size or DEFAULT_MAX_GROUP_SIZE))
        if k < 1:
            raise DispatchError("INVALID_GROUP_SIZE", "max_group_size must be >= 1")
        policy = str(silo_policy or self.silo_policy or "cross")
        if policy not in SILO_POLICIES:
            raise DispatchError("INVALID_SILO_POLICY", f"silo_policy must be one of {SILO_POLICIES}, got {policy!r}")
        order = str(discharge_order or self.discharge_order or "shortest_first")
        if order not in DISCHARGE_ORDERS:
            raise DispatchError("INVALID_DISCHARGE_ORDER", f"discharge_order must be one of {DISCHARGE_ORDERS}, got {order!r}")
        tol = length_tolerance if length_tolerance is not None else self.length_tolerance
        if tol is not None and int(tol) < 0:
            raise DispatchError("INVALID_LENGTH_TOLERANCE", "length_tolerance must be >= 0")
        budget = memory_slot_budget if memory_slot_budget is not None else params.memory_slot_budget
        if budget is not None and int(budget) < 1:
            raise DispatchError("INVALID_MEMORY_BUDGET", "memory_slot_budget must be >= 1")
        return {
            "k": k,
            "silo_policy": policy,
            "order": order,
            "tol": None if tol is None else int(tol),
            "budget": None if budget is None else int(budget),
            "step_s": params.step_duration_s,
            "fixed_s": params.fixed_cycle_s,
            "bytes_per_slot": params.bytes_per_slot,
        }

    # ------------------------------------------------------------- partitions
    def _silo_units(self, pots: Sequence[PotJob], silo_policy: str) -> list[list[PotJob]]:
        """Split pots into independent silo units; 'same' policy never crosses silos."""
        if silo_policy == "same":
            by_silo: dict[str, list[PotJob]] = {}
            for pot in pots:
                by_silo.setdefault(pot.silo_id, []).append(pot)
            return [by_silo[name] for name in sorted(by_silo)]
        return [list(pots)]

    def _arrival_partition(self, pots: Sequence[PotJob], k: int, silo_policy: str = "cross") -> list[RawGroup]:
        groups: list[RawGroup] = []
        for unit in self._silo_units(pots, silo_policy):
            for i in range(0, len(unit), k):
                chunk = list(unit[i : i + k])
                closure = "arrival" if len(chunk) == k else "residual"
                groups.append(RawGroup(chunk, closure))
        return groups

    def _single_partition(self, pots: Sequence[PotJob]) -> list[RawGroup]:
        return [RawGroup(list(pots), "single")]

    def _sorted_chunk_partition(
        self,
        pots: Sequence[PotJob],
        k: int,
        silo_policy: str = "cross",
    ) -> list[RawGroup]:
        groups: list[RawGroup] = []
        for unit in self._silo_units(pots, silo_policy):
            ordered = sorted(unit, key=_pot_sort_key)
            for i in range(0, len(ordered), k):
                chunk = ordered[i : i + k]
                closure = "capacity" if len(chunk) == k else "residual"
                groups.append(RawGroup(chunk, closure))
        return groups

    def _bucket_partition(
        self,
        pots: Sequence[PotJob],
        *,
        k: int,
        budget: int | None,
        tol: int | None,
        silo_policy: str,
    ) -> list[RawGroup]:
        """Greedy length-homogeneous bin packing with capacity / slot-budget / spread caps."""
        silo_units: list[list[PotJob]]
        if silo_policy == "same":
            by_silo: dict[str, list[PotJob]] = {}
            for pot in pots:
                by_silo.setdefault(pot.silo_id, []).append(pot)
            silo_units = [by_silo[name] for name in sorted(by_silo)]
        else:
            silo_units = [list(pots)]

        groups: list[RawGroup] = []
        for unit in silo_units:
            ordered = sorted(unit, key=_pot_sort_key)
            cur: list[PotJob] = []
            cur_t = 0
            start_len: int | None = None
            cur_closure = "capacity"

            def flush(closure: str) -> None:
                nonlocal cur, cur_t, start_len, cur_closure
                if cur:
                    groups.append(RawGroup(cur, closure))
                cur = []
                cur_t = 0
                start_len = None
                cur_closure = "capacity"

            for pot in ordered:
                new_t = max(cur_t, pot.seq_len)
                spread_ok = tol is None or start_len is None or (start_len - pot.seq_len) <= tol
                cap_ok = len(cur) + 1 <= k
                budget_ok = budget is None or (len(cur) + 1) * new_t <= budget
                if cur and not (cap_ok and budget_ok and spread_ok):
                    if not cap_ok:
                        cur_closure = "capacity"
                    elif not budget_ok:
                        cur_closure = "budget"
                    else:
                        cur_closure = "length_tolerance"
                    flush(cur_closure)
                    new_t = pot.seq_len
                cur.append(pot)
                cur_t = new_t
                if start_len is None:
                    start_len = pot.seq_len
            if cur:
                closure = "residual" if len(cur) < k else cur_closure
                if len(cur) == 1 and cur[0].seq_len >= 2 * self._median_len(pots):
                    closure = "long_solo"
                groups.append(RawGroup(cur, closure))
        return groups

    @staticmethod
    def _median_len(pots: Sequence[PotJob]) -> float:
        lengths = sorted(p.seq_len for p in pots)
        if not lengths:
            return 1.0
        mid = len(lengths) // 2
        if len(lengths) % 2:
            return float(lengths[mid])
        return (lengths[mid - 1] + lengths[mid]) / 2.0

    # --------------------------------------------------------------- metrics
    def _order_groups(self, groups: Sequence[RawGroup], policy: str) -> list[int]:
        idx = list(range(len(groups)))
        if policy == "shortest_first":
            idx.sort(key=lambda i: (max(p.seq_len for p in groups[i].members), len(groups[i].members), i))
        elif policy == "longest_first":
            idx.sort(key=lambda i: (-max(p.seq_len for p in groups[i].members), -len(groups[i].members), i))
        # plan_order keeps partition order
        return idx

    def _metrics(
        self,
        raw_groups: Sequence[RawGroup],
        opt: Mapping[str, Any],
        order: Sequence[int],
    ) -> DispatchMetrics:
        step_s = float(opt["step_s"])
        fixed_s = float(opt["fixed_s"])
        bps = int(opt["bytes_per_slot"])
        num_pots = sum(len(g.members) for g in raw_groups)

        durations: list[float] = []
        intra_wait = 0.0
        max_intra_wait = 0.0
        peak_units = 0
        total_padded = 0
        total_slots = 0
        cross_groups = 0
        max_size = 0

        for g in raw_groups:
            members = g.members
            n = len(members)
            t_max = max(p.seq_len for p in members)
            t_min = min(p.seq_len for p in members)
            slots = n * t_max
            padded = slots - sum(p.seq_len for p in members)
            duration = fixed_s + step_s * t_max
            wait_g = step_s * sum(t_max - p.seq_len for p in members)
            durations.append(duration)
            intra_wait += wait_g
            max_intra_wait = max(max_intra_wait, wait_g)
            peak_units = max(peak_units, slots)
            total_padded += padded
            total_slots += slots
            max_size = max(max_size, n)
            if len({p.silo_id for p in members}) > 1:
                cross_groups += 1

        makespan = sum(durations[i] for i in order)
        queue_wait = 0.0
        completion_sum = 0.0
        elapsed = 0.0
        for gi in order:
            n = len(raw_groups[gi].members)
            queue_wait += n * elapsed
            elapsed += durations[gi]
            completion_sum += n * elapsed
        total_wait = intra_wait + queue_wait
        avg_latency = completion_sum / num_pots if num_pots else 0.0

        return DispatchMetrics(
            num_pots=num_pots,
            num_groups=len(raw_groups),
            max_group_size=max_size,
            total_discharge_time_s=makespan,
            makespan_s=makespan,
            total_pot_wait_s=total_wait,
            intra_group_wait_s=intra_wait,
            queue_wait_s=queue_wait,
            avg_pot_discharge_latency_s=avg_latency,
            max_intra_wait_s=max_intra_wait,
            peak_memory_units=peak_units,
            peak_memory_bytes=peak_units * bps,
            total_padded_slots=total_padded,
            total_slot_count=total_slots,
            cross_silo_groups=cross_groups,
        )

    # ------------------------------------------------------------- reason text
    def _group_reason(
        self,
        raw: RawGroup,
        opt: Mapping[str, Any],
        variant: str,
    ) -> tuple[str, str]:
        members = raw.members
        silos = tuple(sorted({p.silo_id for p in members}))
        t_max = max(p.seq_len for p in members)
        t_min = min(p.seq_len for p in members)
        spread = t_max - t_min
        n = len(members)
        k = int(opt["k"])
        slots = n * t_max
        budget = opt.get("budget")

        if variant == "arrival":
            return REASON_ARRIVAL_CHUNK, "按锅次到达顺序连续切块（旧混批基线），未做长度均衡"
        if variant == "single":
            return REASON_SINGLE_BATCH, "全部锅次并入单个大批（旧模式），长短混批填充与峰值内存最高"
        if raw.closure == "budget":
            return (
                REASON_MEMORY_SPLIT,
                f"组槽位 {n}×{t_max}={slots} 触发峰值槽位预算 {budget}，按长度拆组以降低峰值内存",
            )
        if raw.closure == "length_tolerance":
            return (
                REASON_LENGTH_MATCH,
                f"同组锅序长度集中在 {t_min}~{t_max}（极差 {spread}，容差 {opt.get('tol')}），长度档匹配减少填充与短锅等待",
            )
        if raw.closure == "long_solo" or (n == 1 and t_max >= 2 * self._median_len([p for p in members])):
            return REASON_SOLO_LONG, f"长锅（序列长度 {t_max}）单独成组，避免短锅陪等并压低该组槽位峰值"
        if n == 1:
            return REASON_SOLO_RESIDUAL, "容量切分后的残余锅次单独成组，保证每锅都有确定去向"
        if opt["silo_policy"] == "same":
            return REASON_SILO_AFFINITY, f"料仓亲和策略：仅将 {silos[0]} 同料仓锅次同批（{n}/{k} 槽）"
        if len(silos) > 1:
            return (
                REASON_CROSS_SILO_FILL,
                f"跨料仓 {','.join(silos)} 凑批补满 {n}/{k} 容量槽，同样负载下可多出锅，长度极差 {spread} 受控",
            )
        return REASON_CAPACITY_FILL, f"长度相近且同料仓锅次按容量 {n}/{k} 填满同批"

    def _assignment_reason(
        self,
        pot: PotJob,
        raw: RawGroup,
        group_code: str,
        group_text: str,
        opt: Mapping[str, Any],
        variant: str,
        discharge_index: int = 0,
    ) -> tuple[str, str, dict[str, Any]]:
        t_max = max(p.seq_len for p in raw.members)
        silos = tuple(sorted({p.silo_id for p in raw.members}))
        factors: dict[str, Any] = {
            "seq_len": pot.seq_len,
            "valid_len": pot.valid_len,
            "group_max_seq_len": t_max,
            "length_gap_to_longest": t_max - pot.seq_len,
            "group_size": len(raw.members),
            "max_group_size": int(opt["k"]),
            "discharge_index": discharge_index,
            "slot_count": len(raw.members) * t_max,
            "memory_units": len(raw.members) * t_max,
            "memory_slot_budget": opt.get("budget"),
            "silo_id": pot.silo_id,
            "group_silos": list(silos),
            "cross_silo": len(silos) > 1,
            "silo_policy": opt["silo_policy"],
            "closure": raw.closure,
            "variant": variant,
        }
        if group_code == REASON_LENGTH_MATCH:
            text = (
                f"锅 {pot.pot_id} 序列长 {pot.seq_len}，与同组长度档（{min(p.seq_len for p in raw.members)}~{t_max}）"
                f"接近，长短差仅 {t_max - pot.seq_len}，同批复算与逐锅计算对齐且等待最短"
            )
        elif group_code == REASON_CROSS_SILO_FILL:
            text = (
                f"锅 {pot.pot_id} 来自料仓 {pot.silo_id}，与 {','.join(s for s in silos if s != pot.silo_id) or '同仓'} "
                f"锅次跨仓凑批至 {len(raw.members)}/{int(opt['k'])} 槽；短锅等待长锅的差值 "
                f"{t_max - pot.seq_len} 已按长度档收敛"
            )
        elif group_code == REASON_MEMORY_SPLIT:
            text = (
                f"锅 {pot.pot_id}（长 {pot.seq_len}）所在组 {len(raw.members)}×{t_max}="
                f"{len(raw.members) * t_max} 槽超过预算 {opt.get('budget')}，拆组后峰值内存下降"
            )
        elif group_code == REASON_SOLO_LONG:
            text = f"锅 {pot.pot_id} 为长序列锅（{pot.seq_len} 步），单独成组先/后出，避免与短锅混批放大等待和内存"
        elif group_code == REASON_SOLO_RESIDUAL:
            text = f"锅 {pot.pot_id} 是容量切分残余，单锅成组并保留完整温控回执"
        elif group_code == REASON_SILO_AFFINITY:
            text = f"料仓策略 same 下锅 {pot.pot_id}（{pot.silo_id}）仅与同料仓锅次同批"
        elif group_code == REASON_ARRIVAL_CHUNK:
            text = f"旧基线按到达序将锅 {pot.pot_id} 编入第 {discharge_index + 1} 个连续切块（未做长度均衡）"
        elif group_code == REASON_SINGLE_BATCH:
            text = f"旧模式将锅 {pot.pot_id} 与全部 {len(raw.members) - 1} 锅并入单批，填充槽与峰值内存最大"
        else:
            text = f"锅 {pot.pot_id} 按容量槽位编入同批（{len(raw.members)}/{int(opt['k'])}）"
        return group_code, text, factors

    # ------------------------------------------------------------- public API
    def baseline_partition(self, pots: Sequence[PotJob], params: ThermalControlParams, *, k: int | None = None) -> tuple[list[RawGroup], dict[str, Any]]:
        opt = self._resolve(params, max_group_size=k, silo_policy="cross", discharge_order="plan_order",
                            memory_slot_budget=None, length_tolerance=None)
        return self._arrival_partition(pots, opt["k"]), opt

    def plan(
        self,
        pots: Sequence[PotJob],
        pin: Any,
        *,
        strategy: str = "length_aware",
        discharge_order: str | None = None,
        silo_policy: str | None = None,
        max_group_size: int | None = None,
        memory_slot_budget: int | None = None,
        length_tolerance: int | None = None,
        compare_baseline: bool = True,
        created_at: str | None = None,
    ) -> DispatchPlan:
        if not pots:
            raise DispatchError("EMPTY_POT_SET", "dispatch requires at least one pot")
        if strategy not in ("length_aware", "length_sorted", "arrival_chunk", "single_batch"):
            raise DispatchError("INVALID_STRATEGY", f"unknown strategy {strategy!r}")
        params = pin.control_params()
        opt = self._resolve(
            params,
            max_group_size=max_group_size,
            silo_policy=silo_policy,
            discharge_order=discharge_order,
            memory_slot_budget=memory_slot_budget,
            length_tolerance=length_tolerance,
        )
        pots_tuple = tuple(pots)
        now = created_at or _utc_now_iso()

        # Legacy baseline: arrival-order chunks, discharged in arrival order.
        base_opt = dict(opt)
        base_opt["order"] = "plan_order"
        base_raw = self._arrival_partition(pots_tuple, opt["k"])
        base_order = self._order_groups(base_raw, "plan_order")
        base_metrics = self._metrics(base_raw, base_opt, base_order)

        chosen_raw: list[RawGroup]
        chosen_variant: str
        chosen_order_policy = opt["order"]

        if strategy == "arrival_chunk":
            chosen_raw, chosen_variant = self._arrival_partition(pots_tuple, opt["k"], opt["silo_policy"]), "arrival"
            chosen_order_policy = "plan_order"
        elif strategy == "single_batch":
            chosen_raw, chosen_variant = self._single_partition(pots_tuple), "single"
        elif strategy == "length_sorted":
            chosen_raw, chosen_variant = self._sorted_chunk_partition(
                pots_tuple, opt["k"], opt["silo_policy"]
            ), "sorted"
        else:
            chosen_raw, chosen_variant = self._search_length_aware(pots_tuple, opt, base_metrics)

        order_idx = self._order_groups(chosen_raw, chosen_order_policy)
        metrics = self._metrics(chosen_raw, opt, order_idx)

        comparison = None
        if compare_baseline and strategy != "arrival_chunk":
            comparison = self._build_comparison(base_metrics, metrics)
        elif compare_baseline:
            comparison = self._build_comparison(base_metrics, metrics, baseline_strategy="arrival_chunk")

        plan_id = self._plan_id(pots_tuple, pin, strategy, opt, chosen_raw)
        groups = self._build_groups(
            plan_id=plan_id,
            raw_groups=chosen_raw,
            order_idx=order_idx,
            opt=opt,
            variant=chosen_variant,
            metrics=metrics,
        )

        return DispatchPlan(
            plan_id=plan_id,
            strategy=strategy,
            discharge_order_policy=chosen_order_policy,
            silo_policy=opt["silo_policy"],
            created_at=now,
            pin=pin,
            pot_order=tuple(p.pot_id for p in pots_tuple),
            groups=tuple(groups),
            discharge_order=tuple(g.group_id for g in sorted(groups, key=lambda g: g.discharge_index)),
            metrics=metrics,
            comparison=comparison,
            options={
                **{k: v for k, v in opt.items() if k != "order"},
                "discharge_order": chosen_order_policy,
                "selected_variant": chosen_variant,
            },
        )

    def _search_length_aware(
        self,
        pots: Sequence[PotJob],
        opt: Mapping[str, Any],
        base_metrics: DispatchMetrics,
    ) -> tuple[list[RawGroup], str]:
        k = int(opt["k"])
        max_len = max(p.seq_len for p in pots)
        spread = max_len - min(p.seq_len for p in pots)

        candidates: list[tuple[str, list[RawGroup]]] = []
        candidates.append(
            ("sorted_chunk", self._sorted_chunk_partition(pots, k, opt["silo_policy"]))
        )

        tol_values: list[int | None] = [None]
        if spread > 1:
            tol_values.extend(sorted({max(1, int(round(spread * f))) for f in (0.1, 0.25, 0.5)}))
        for tol in tol_values:
            candidates.append(
                (f"bucket_tol{tol}", self._bucket_partition(pots, k=k, budget=None, tol=tol, silo_policy=opt["silo_policy"]))
            )

        budget_values: list[int | None] = []
        if opt.get("budget") is not None:
            budget_values.append(int(opt["budget"]))
        budget_values.extend([base_metrics.peak_memory_units, max(1, int(base_metrics.peak_memory_units * 0.75)),
                              max(1, int(base_metrics.peak_memory_units * 0.5))])
        seen_budgets: set[int] = set()
        for budget in budget_values:
            if budget in seen_budgets:
                continue
            seen_budgets.add(budget)
            candidates.append(
                (f"bucket_budget{budget}", self._bucket_partition(pots, k=k, budget=budget, tol=opt.get("tol"), silo_policy=opt["silo_policy"]))
            )
            candidates.append(
                (f"bucket_budget{budget}_tol", self._bucket_partition(
                    pots, k=k, budget=budget,
                    tol=max(1, int(round(spread * 0.25))) if spread > 1 else None,
                    silo_policy=opt["silo_policy"],
                ))
            )

        # Evaluate every candidate under the requested discharge order.
        scored: list[tuple[tuple[int, float, int], str, list[RawGroup], DispatchMetrics]] = []
        base_mk = max(base_metrics.makespan_s, 1e-9)
        base_pm = max(base_metrics.peak_memory_units, 1)
        base_wait = max(base_metrics.total_pot_wait_s, 1e-9)
        base_ng = max(base_metrics.num_groups, 1)
        for label, raw in candidates:
            order = self._order_groups(raw, opt["order"])
            m = self._metrics(raw, opt, order)
            dual = 0 if (m.makespan_s <= base_metrics.makespan_s + 1e-9 and m.peak_memory_units <= base_metrics.peak_memory_units) else 1
            score = (
                0.40 * (m.makespan_s / base_mk)
                + 0.35 * (m.peak_memory_units / base_pm)
                + 0.15 * (m.total_pot_wait_s / base_wait)
                + 0.10 * (m.num_groups / base_ng)
            )
            scored.append(((dual, score, len(label)), label, raw, m))

        scored.sort(key=lambda item: (item[0][0], item[0][1], item[0][2], item[1]))
        _, label, raw, _ = scored[0]
        return raw, f"length_aware_search:{label}"

    def _build_comparison(self, base: DispatchMetrics, opt_metrics: DispatchMetrics, *, baseline_strategy: str = "arrival_chunk") -> MetricComparison:
        dt = opt_metrics.total_discharge_time_s - base.total_discharge_time_s
        dpm = opt_metrics.peak_memory_bytes - base.peak_memory_bytes
        dw = opt_metrics.total_pot_wait_s - base.total_pot_wait_s
        time_pct = (base.total_discharge_time_s - opt_metrics.total_discharge_time_s) / max(base.total_discharge_time_s, 1e-9) * 100.0
        mem_pct = (base.peak_memory_bytes - opt_metrics.peak_memory_bytes) / max(base.peak_memory_bytes, 1) * 100.0
        return MetricComparison(
            baseline_strategy=baseline_strategy,
            baseline=base,
            optimized=opt_metrics,
            discharge_time_delta_s=dt,
            discharge_time_improvement_pct=time_pct,
            peak_memory_delta_bytes=dpm,
            peak_memory_improvement_pct=mem_pct,
            wait_delta_s=dw,
            both_headline_improved=(dt < -1e-9 and dpm < 0),
        )

    def _plan_id(self, pots: Sequence[PotJob], pin: Any, strategy: str, opt: Mapping[str, Any], raw_groups: Sequence[RawGroup]) -> str:
        material = json.dumps(
            {
                "strategy": strategy,
                "pin_hash": pin.config_hash,
                "opt": {k: v for k, v in opt.items()},
                "pots": [[p.pot_id, p.seq_len, p.valid_len, p.silo_id, p.arrival_index] for p in pots],
                "partition": [[p.pot_id for p in g.members] for g in raw_groups],
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return _stable_hash(material, prefix="PLAN-")

    def _build_groups(
        self,
        *,
        plan_id: str,
        raw_groups: Sequence[RawGroup],
        order_idx: Sequence[int],
        opt: Mapping[str, Any],
        variant: str,
        metrics: DispatchMetrics,
    ) -> list[DispatchGroup]:
        ordered_raw = [raw_groups[i] for i in order_idx]
        groups: list[DispatchGroup] = []
        discharge_seq = 0
        for discharge_index, raw in enumerate(ordered_raw):
            group_id = f"{plan_id}-G{discharge_index + 1:02d}"
            code, text = self._group_reason(raw, opt, variant if variant in {"arrival", "single"} else variant.split(":")[-1] if ":" in variant else variant)
            assignments: list[GroupAssignment] = []
            for position, pot in enumerate(raw.members, start=1):
                discharge_seq += 1
                a_code, a_text, factors = self._assignment_reason(
                    pot, raw, code, text, opt, variant, discharge_index=discharge_index
                )
                assignments.append(
                    GroupAssignment(
                        pot_id=pot.pot_id,
                        group_id=group_id,
                        group_position=position,
                        discharge_seq=discharge_seq,
                        reason_code=a_code,
                        reason_text=a_text,
                        factors=factors,
                    )
                )
            t_max = max(p.seq_len for p in raw.members)
            t_min = min(p.seq_len for p in raw.members)
            n = len(raw.members)
            slots = n * t_max
            step_s = float(opt["step_s"])
            duration = float(opt["fixed_s"]) + step_s * t_max
            intra_wait = step_s * sum(t_max - p.seq_len for p in raw.members)
            groups.append(
                DispatchGroup(
                    group_id=group_id,
                    pot_ids=tuple(p.pot_id for p in raw.members),
                    silo_ids=tuple(sorted({p.silo_id for p in raw.members})),
                    discharge_index=discharge_index,
                    max_seq_len=t_max,
                    min_seq_len=t_min,
                    length_spread=t_max - t_min,
                    total_steps=sum(p.seq_len for p in raw.members),
                    slot_count=slots,
                    padded_slots=slots - sum(p.seq_len for p in raw.members),
                    duration_units=t_max,
                    duration_s=duration,
                    intra_wait_s=intra_wait,
                    memory_units=slots,
                    peak_memory_bytes=slots * int(opt["bytes_per_slot"]),
                    cross_silo=len({p.silo_id for p in raw.members}) > 1,
                    reason_code=code,
                    reason_text=text,
                    assignments=tuple(assignments),
                )
            )
        return groups
