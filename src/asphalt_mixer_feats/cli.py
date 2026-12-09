"""Command-line interface for asphalt_mixer_feats."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from .feat_coordinator import build_default_coordinator


def _read_json_file(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="asphalt_mixer_feats.cli",
        description="Asphalt mixing station feature schema bridge, causal guard, and outage fallback CLI",
    )
    parser.add_argument("--db-path", help="Override SQLite WAL database path")
    parser.add_argument("--contract-path", help="Override initial contract JSON path")
    parser.add_argument("--seed-path", help="Override unit baseline seed JSON path")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end extraction, drift probe, and audit export on sample data")
    sub.add_parser("degraded", help="Run leakage, outage, cyclic DAG, stale lock, and empty-positive probes")
    run_p = sub.add_parser("run", help="Run peak mixed-batch dispatch on the default (or given) jobs JSON")
    run_p.add_argument("--input", help="Path to dispatch jobs JSON (defaults to sample_data/peak_dispatch_jobs.json)")

    extract_p = sub.add_parser("extract", help="Extract features from a JSON sensor stream file")
    extract_p.add_argument("--input", required=True, help="Path to telemetry stream JSON")
    extract_p.add_argument("--decision-ts", help="Override decision_ts cutoff")

    contract_p = sub.add_parser("contract", help="Inspect, publish, or rollback feature contract versions")
    contract_p.add_argument("--action", choices=["state", "publish", "rollback"], default="state")
    contract_p.add_argument("--expected-version", type=int, help="Optimistic lock expected_version")
    contract_p.add_argument("--target-version", type=int, help="Target version for rollback")
    contract_p.add_argument("--patch-json", help="Inline JSON patch for publish")
    contract_p.add_argument("--actor", default="cli-operator")
    contract_p.add_argument("--reason", default="cli-update")

    probe_p = sub.add_parser("probe", help="Evaluate feature drift PSI/JS and alert Precision/Recall")
    probe_p.add_argument("--input", help="Path to drift evaluation JSON (defaults to sample_data)")

    dispatch_p = sub.add_parser(
        "dispatch",
        help="Peak mixed-batch planning, aligned run, receipts query, and same-load benchmark",
    )
    dispatch_p.add_argument("--input", help="Path to dispatch jobs JSON (defaults to sample_data/peak_dispatch_jobs.json)")
    dispatch_p.add_argument("--action", choices=["plan", "run", "receipts", "bench"], default="run")
    dispatch_p.add_argument("--pot-id", help="Query receipts for one pot_id")
    dispatch_p.add_argument("--receipt-id", help="Query one receipt by receipt_id")
    dispatch_p.add_argument("--strategy", choices=["length_aware", "length_sorted", "arrival_chunk", "single_batch"])
    dispatch_p.add_argument("--silo-policy", choices=["cross", "same"])
    dispatch_p.add_argument("--discharge-order", choices=["shortest_first", "longest_first", "plan_order"])
    dispatch_p.add_argument("--max-group-size", type=int)
    dispatch_p.add_argument("--contract-version", type=int, help="Pin a specific contract revision for this run")
    dispatch_p.add_argument("--repeats", type=int, default=50, help="Benchmark repeat count")

    bench_p = sub.add_parser("bench", help="Same-load naive-vs-dispatch time and peak-memory benchmark")
    bench_p.add_argument("--input", help="Path to dispatch jobs JSON (defaults to peak dispatch sample)")
    bench_p.add_argument("--repeats", type=int, default=50)

    fuzz_p = sub.add_parser("fuzz", help="Randomized alignment/invariant and concurrent contract churn probe")
    fuzz_p.add_argument("--seed", type=int, default=2611)
    fuzz_p.add_argument("--rounds", type=int, default=24)
    fuzz_p.add_argument("--workers", type=int, default=4)
    fuzz_p.add_argument("--stress-seconds", type=float, default=6.0)
    replay_p = sub.add_parser("fault-replay", help="Alias for fuzz: adversarial fault/concurrency replay")
    replay_p.add_argument("--seed", type=int, default=2611)
    replay_p.add_argument("--rounds", type=int, default=24)
    replay_p.add_argument("--workers", type=int, default=4)
    replay_p.add_argument("--stress-seconds", type=float, default=6.0)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command in ("fuzz", "fault-replay"):
        from .mixer_dispatch.fuzz import run_dispatch_fuzz

        report = run_dispatch_fuzz(
            seed=getattr(args, "seed", 2611),
            rounds=getattr(args, "rounds", 24),
            workers=getattr(args, "workers", 4),
            stress_seconds=getattr(args, "stress_seconds", 6.0),
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report.get("all_passed") else 1

    coord = build_default_coordinator(
        db_path=args.db_path,
        contract_path=args.contract_path,
        seed_path=args.seed_path,
    )

    default_dispatch = Path(__file__).resolve().parents[2] / "sample_data" / "peak_dispatch_jobs.json"

    if args.command == "demo":
        result = coord.run_demo()
    elif args.command == "degraded":
        result = coord.run_degraded_scenarios()
    elif args.command == "run":
        target_path = Path(args.input) if args.input else default_dispatch
        result = coord.run_dispatch(_read_json_file(target_path))
    elif args.command == "extract":
        payload = _read_json_file(args.input)
        if args.decision_ts:
            payload["decision_ts"] = args.decision_ts
        result = coord.extract_features(payload)
    elif args.command == "dispatch":
        if args.action == "receipts":
            result = coord.dispatch_receipts(
                pot_id=args.pot_id,
                receipt_id=args.receipt_id,
            )
        else:
            target_path = Path(args.input) if args.input else default_dispatch
            payload = _read_json_file(target_path)
            if args.strategy:
                payload["strategy"] = args.strategy
            if args.silo_policy:
                payload["silo_policy"] = args.silo_policy
            if args.discharge_order:
                payload["discharge_order"] = args.discharge_order
            if args.max_group_size is not None:
                payload["max_group_size"] = args.max_group_size
            if args.contract_version is not None:
                payload["contract_version"] = args.contract_version
            if args.action == "plan":
                result = coord.plan_dispatch(payload)
            elif args.action == "bench":
                result = coord.dispatch_benchmark(payload, repeats=args.repeats)
            else:
                result = coord.run_dispatch(payload)
    elif args.command == "bench":
        target_path = Path(args.input) if args.input else default_dispatch
        payload = _read_json_file(target_path)
        result = coord.dispatch_benchmark(payload, repeats=args.repeats)
    elif args.command == "contract":
        if args.action == "state":
            result = coord.contract_state()
        elif args.action == "publish":
            if args.expected_version is None or not args.patch_json:
                parser.error("publish requires --expected-version and --patch-json")
            patch = json.loads(args.patch_json)
            result = coord.publish_contract(
                {
                    "expected_version": args.expected_version,
                    "contract_patch": patch,
                    "actor": args.actor,
                    "reason": args.reason,
                }
            )
        else:
            if args.expected_version is None or args.target_version is None:
                parser.error("rollback requires --expected-version and --target-version")
            result = coord.rollback_contract(
                {
                    "expected_version": args.expected_version,
                    "target_version": args.target_version,
                    "actor": args.actor,
                    "reason": args.reason,
                }
            )
    else:
        default_probe = Path(__file__).resolve().parents[2] / "sample_data" / "asphalt_drift_eval.json"
        target_path = Path(args.input) if args.input else default_probe
        result = coord.probe_drift(_read_json_file(target_path))

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
