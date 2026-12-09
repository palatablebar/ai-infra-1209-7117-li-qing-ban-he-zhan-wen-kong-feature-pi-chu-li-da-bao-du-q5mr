"""Deterministic adversarial and concurrency probes for mixer_dispatch.

``run_dispatch_fuzz`` generates randomized peak workloads (shuffled arrival order,
mixed lengths, explicit empty/masked slots, multiple silos), verifies plan
completeness and batch/per-pot alignment under every policy, and hammers the contract
vault with concurrent publish/rollback while dispatch runs execute. Every run must
pin exactly one contract hash and stay aligned with same-version per-pot recompute.
"""

from __future__ import annotations

import json
import random
import tempfile
import threading
from pathlib import Path
from typing import Any

from asphalt_mixer_feats.asphalt_contract_vault.service import AsphaltContractVaultService
from asphalt_mixer_feats.asphalt_wal_db import AsphaltWalDb
from asphalt_mixer_feats.mixer_dispatch.service import MixerDispatchService


DEFAULT_CONTRACT: dict[str, Any] = {
    "contract_id": "fuzz-ac16-contract",
    "version": 1,
    "schema_generation": "v3",
    "plant_id": "PLANT-FUZZ-01",
    "temp_bounds_c": {"min": 115.0, "max": 205.0, "target": 165.0, "tolerance": 12.0},
    "bitumen_ratio_bounds": {"min": 0.03, "max": 0.072, "target": 0.048},
    "current_bounds_a": {"min": 12.0, "max": 450.0, "target": 148.0},
    "outage_policy": {
        "max_neighbor_lag_s": 45,
        "baseline_window_size": 10,
        "plant_defaults": {
            "discharge_temp_c": 164.5,
            "bitumen_ratio": 0.048,
            "mixer_current_a": 148.0,
            "fines_0075_pct": 5.8,
        },
    },
    "feature_dag": [
        {"name": "fines_0075_pct", "deps": [], "formula": "identity"},
        {"name": "bitumen_ratio", "deps": [], "formula": "identity"},
        {"name": "discharge_temp_c", "deps": [], "formula": "identity"},
        {"name": "mixer_current_a", "deps": [], "formula": "identity"},
    ],
}

SILOS = ("SILO-NORTH-01", "SILO-SOUTH-02", "SILO-EAST-03")


def make_random_pots(rng: random.Random, count: int) -> list[dict[str, Any]]:
    pots: list[dict[str, Any]] = []
    for i in range(count):
        length = rng.choice([1, 1, 2, 3, rng.randint(4, 14), rng.randint(15, 28)])
        steps: list[dict[str, Any]] = []
        for t in range(length):
            masked = rng.random() < 0.12
            step: dict[str, Any] = {
                "discharge_temp_c": round(150.0 + 3.0 * t + rng.uniform(-4.0, 4.0), 4),
                "bitumen_ratio": round(0.044 + 0.004 * rng.random(), 6),
                "mixer_current_a": round(130.0 + 6.0 * t + rng.uniform(-8.0, 8.0), 3),
                "fines_0075_pct": round(4.5 + rng.random() * 3.0, 4),
            }
            if masked:
                step["valid_mask"] = False
                step.update({"discharge_temp_c": 9999.0, "bitumen_ratio": 9.99,
                             "mixer_current_a": 99999.0, "fines_0075_pct": 99.0})
            steps.append(step)
        pots.append(
            {
                "pot_id": f"FUZZ-POT-{i:04d}",
                "mixer_id": f"MIXER-{rng.choice(['A1', 'B2', 'C3'])}",
                "silo_id": rng.choice(SILOS),
                "arrival_index": i,
                "steps": steps,
            }
        )
    rng.shuffle(pots)
    return pots


def _build_isolated_service(tmp_dir: Path) -> tuple[MixerDispatchService, AsphaltContractVaultService, AsphaltWalDb]:
    db_path = tmp_dir / "fuzz_dispatch.sqlite3"
    db = AsphaltWalDb(db_path)
    db.ensure_initialized(DEFAULT_CONTRACT)
    vault = AsphaltContractVaultService(db, DEFAULT_CONTRACT)
    service = MixerDispatchService(vault=vault, db=db)
    return service, vault, db


def run_dispatch_fuzz(
    seed: int = 2611,
    rounds: int = 24,
    workers: int = 4,
    stress_seconds: float = 6.0,
) -> dict[str, Any]:
    """Run randomized invariant checks plus a concurrent contract-change stress loop."""
    rng = random.Random(seed)
    invariants: list[dict[str, Any]] = []
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="dispatch-fuzz-") as tmp:
        tmp_path = Path(tmp)
        service, vault, db = _build_isolated_service(tmp_path)

        # ---- deterministic randomized planning/alignment invariants ----
        for r in range(rounds):
            pots = make_random_pots(rng, rng.randint(1, 26))
            policy = rng.choice(["cross", "same"])
            order = rng.choice(["shortest_first", "longest_first", "plan_order"])
            strategy = rng.choice(["length_aware", "length_sorted", "arrival_chunk"])
            payload = {
                "pots": pots,
                "strategy": strategy,
                "silo_policy": policy,
                "discharge_order": order,
                "max_group_size": rng.choice([2, 3, 4, 6]),
            }
            try:
                result = service.run_dispatch(payload)
            except Exception as exc:  # pragma: no cover - reported as failure
                failures.append(f"round {r} run raised {type(exc).__name__}: {exc}")
                continue

            plan = result.plan
            assigned = [a.pot_id for g in plan.groups for a in g.assignments]
            checks = {
                "round": r,
                "pots": len(pots),
                "groups": len(plan.groups),
                "all_pots_assigned_once": sorted(assigned) == sorted(p["pot_id"] for p in pots) and len(assigned) == len(pots),
                "capacity_respected": all(len(g.pot_ids) <= payload["max_group_size"] for g in plan.groups),
                "silo_policy_held": all((policy == "cross" or len(g.silo_ids) == 1) for g in plan.groups),
                "all_aligned": result.all_aligned,
                "single_contract": result.single_contract_per_run,
                "receipts_complete": result.receipt_count == len(pots),
                "reasons_present": all(r.grouping_reason_code and r.grouping_reason for r in result.receipts),
                "contract_recorded": all(r.config_hash == plan.pin.config_hash and r.contract_version == plan.pin.contract_version for r in result.receipts),
            }
            # Order-independence: permute input pots and compare per-pot vectors.
            permuted = list(pots)
            rng.shuffle(permuted)
            result2 = service.run_dispatch({**payload, "pots": permuted, "run_id": f"FUZZ-PERM-{r}"})
            vec1 = {r.pot_id: r.feature_vector for r in result.receipts}
            vec2 = {r.pot_id: r.feature_vector for r in result2.receipts}
            checks["order_invariant"] = all(vec1[p] == vec2[p] for p in vec1)
            checks["max_alignment_error"] = result.alignment_max_error
            invariants.append(checks)
            for key in ("all_pots_assigned_once", "capacity_respected", "silo_policy_held",
                        "all_aligned", "single_contract", "receipts_complete",
                        "reasons_present", "contract_recorded", "order_invariant"):
                if not checks[key]:
                    failures.append(f"round {r} check {key} failed: {checks}")

        # ---- concurrent publish/rollback vs dispatch runs ----
        workload = make_random_pots(random.Random(seed + 1), 12)
        stop = threading.Event()
        stress_errors: list[str] = []
        run_counter = {"n": 0}
        counter_lock = threading.Lock()

        def publisher_loop(actor: str, patches: list[dict[str, Any]]) -> None:
            pi = 0
            while not stop.is_set():
                state = vault.current_state()
                patch = patches[pi % len(patches)]
                pi += 1
                try:
                    vault.publish_contract(
                        expected_version=state.active_version,
                        contract_patch=patch,
                        actor=actor,
                        reason="fuzz-concurrent-version",
                    )
                except Exception:
                    # Optimistic-lock contention is expected; retry with fresh state.
                    pass

        def rollback_loop() -> None:
            while not stop.is_set():
                state = vault.current_state()
                try:
                    vault.rollback_contract(
                        expected_version=state.active_version,
                        target_version=1,
                        actor="fuzz-rollback",
                        reason="fuzz-concurrent-rollback",
                    )
                except Exception:
                    pass

        def runner_loop(worker_id: int) -> None:
            local_rng = random.Random(seed + worker_id)
            while not stop.is_set():
                pots = [dict(p) for p in workload]
                local_rng.shuffle(pots)
                try:
                    res = service.run_dispatch({
                        "pots": pots,
                        "strategy": local_rng.choice(["length_aware", "length_sorted"]),
                        "max_group_size": 4,
                        "run_id": f"FUZZ-CONC-{worker_id}-{local_rng.randint(0, 10**9)}",
                    })
                    if not res.single_contract_per_run or not res.all_aligned:
                        stress_errors.append(
                            f"worker {worker_id}: single={res.single_contract_per_run} aligned={res.all_aligned} "
                            f"err={res.alignment_max_error}"
                        )
                    for receipt in res.receipts:
                        rev = db.get_contract_revision(receipt.contract_version)
                        if rev is None or rev["config_hash"] != receipt.config_hash:
                            stress_errors.append(f"worker {worker_id}: receipt pin {receipt.contract_version}/{receipt.config_hash} not in revisions")
                except Exception as exc:
                    stress_errors.append(f"worker {worker_id} raised {type(exc).__name__}: {exc}")
                with counter_lock:
                    run_counter["n"] += 1

        threads: list[threading.Thread] = []
        patches = [
            {"current_bounds_a": {"target": 152.0}},
            {"current_bounds_a": {"target": 160.0}},
            {"dispatch_control": {"ema_alpha": 0.5}},
            {"temp_bounds_c": {"target": 168.0, "tolerance": 10.0}},
        ]
        threads.append(threading.Thread(target=publisher_loop, args=("fuzz-pub-a", patches[:2]), daemon=True))
        threads.append(threading.Thread(target=publisher_loop, args=("fuzz-pub-b", patches[2:]), daemon=True))
        threads.append(threading.Thread(target=rollback_loop, daemon=True))
        for w in range(workers):
            threads.append(threading.Thread(target=runner_loop, args=(w,), daemon=True))
        for t in threads:
            t.start()
        # Let the stress run briefly (deterministic enough for invariant checking).
        stop.wait(timeout=max(0.2, float(stress_seconds)))
        stop.set()
        for t in threads:
            t.join(timeout=5.0)

        final_state = vault.current_state()
        receipt_rows = db.list_dispatch_receipts(limit=5000)

    summary = {
        "seed": seed,
        "rounds": rounds,
        "random_invariant_rounds": len(invariants),
        "random_failures": failures,
        "concurrency": {
            "workers": workers,
            "stress_seconds": stress_seconds,
            "dispatch_runs": run_counter["n"],
            "stress_errors": stress_errors[:20],
            "stress_error_count": len(stress_errors),
            "final_active_version": final_state.active_version,
            "final_config_hash": final_state.config_hash,
            "persisted_receipt_rows": len(receipt_rows),
        },
        "all_passed": not failures and not stress_errors,
        "round_checks": invariants,
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="mixer_dispatch adversarial fuzz and concurrency probe")
    parser.add_argument("--seed", type=int, default=2611)
    parser.add_argument("--rounds", type=int, default=24)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--stress-seconds", type=float, default=6.0)
    args = parser.parse_args(argv)
    report = run_dispatch_fuzz(
        seed=args.seed,
        rounds=args.rounds,
        workers=args.workers,
        stress_seconds=args.stress_seconds,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
