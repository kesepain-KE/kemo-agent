"""Run Kemo gates, or inspect the exact scope with --dry-run."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import subprocess
import tempfile
import sys

from .runner import execute, select_stages, stages
from .selection import AREAS, MODES, ROOT, changed_paths, local_plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=[*MODES, "core", *AREAS])
    parser.add_argument("--base", help="also include committed changes since this revision")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only", action="append", default=[], help="rerun a named stage, never release-ready")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--timeout", type=float, default=3600, help="seconds per stage")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    if args.base and args.suite not in {"quick", "standard"}:
        parser.error("--base only applies to quick and standard")
    files = changed_paths(base=args.base) if args.suite in {"quick", "standard"} else None
    plan = local_plan(args.suite, files)
    try:
        selected = select_stages(stages(plan, files), args.only)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{args.suite} -> {plan.mode}: {plan.reason} {', '.join(plan.areas)}")
    if args.dry_run:
        for stage in selected:
            print(f"{stage.name}: {subprocess.list2cmdline(stage.command)}")
        return 0
    parent = ROOT / "tmp/validation"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=args.suite + "-", dir=parent))
    return execute(args.suite, plan, selected, partial=bool(args.only), directory=directory,
                   timeout=args.timeout, report=args.report or directory / "report.json")


if __name__ == "__main__":
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(encoding="utf-8")
    raise SystemExit(main())
