"""Module entry point: ``python -m asphalt_mixer_feats.mixer_dispatch ...``.

Forwards ``run|plan|bench`` to the repository CLI dispatch subcommand and ``fuzz``
to the adversarial/concurrency probe.
"""

from __future__ import annotations

import sys

from asphalt_mixer_feats.cli import main as cli_main


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "fuzz":
        from .fuzz import main as fuzz_main

        return fuzz_main(args[1:])
    action = "run"
    rest = args
    if args and args[0] in {"run", "plan", "bench", "receipts"}:
        action = args[0]
        rest = args[1:]
    return cli_main(["dispatch", "--action", action, *rest])


if __name__ == "__main__":
    raise SystemExit(main())
