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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    coord = build_default_coordinator(
        db_path=args.db_path,
        contract_path=args.contract_path,
        seed_path=args.seed_path,
    )

    if args.command == "demo":
        result = coord.run_demo()
    elif args.command == "degraded":
        result = coord.run_degraded_scenarios()
    elif args.command == "extract":
        payload = _read_json_file(args.input)
        if args.decision_ts:
            payload["decision_ts"] = args.decision_ts
        result = coord.extract_features(payload)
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
