"""The planner hands off JSON as data, never as a shell expression."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from .runner import WEB, frontend_command, junit
from .selection import ROOT, SEPARATE, backend_args, changed_paths, ci_plan


def plan_job() -> None:
    base = os.environ.get("KEMO_BASE")
    event = os.environ["GITHUB_EVENT_NAME"]
    files = changed_paths(base=base, merge_base=event == "pull_request") if base else None
    plan = ci_plan(files, event, os.environ["GITHUB_REF"])
    print(f"CI: {plan['mode']}, {len(plan['matrix']['include'])} platforms")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        for key, value in plan.items():
            print(key, json.dumps(value) if not isinstance(value, str) else value, sep="=", file=out)


def run_backend() -> int:
    paths = json.loads(os.environ["KEMO_TARGETS"])
    if not isinstance(paths, list) or not paths:
        raise ValueError("Missing backend targets")
    if paths != ["tests"]:
        for path in paths:
            if not path.startswith("tests/") or ".." in path or "\\" in path:
                raise ValueError("Invalid backend target")
    mode = os.environ["KEMO_MODE"]
    if mode not in {"scoped", "standard", "full"} or (paths == ["tests"]) != (mode == "full"):
        raise ValueError("Backend targets do not match the planned gate")
    # Stop, wire and template contracts are independent mandatory CI steps.
    selected = [p for p in paths if p not in SEPARATE]
    if not selected:
        raise ValueError("Empty backend selection")
    return subprocess.call([
        sys.executable, "-m", "pytest", "-v", "--durations=12", "--junitxml=tmp/ci-backend.xml",
        *backend_args(selected),
    ], cwd=ROOT)


def run_frontend() -> int:
    paths = json.loads(os.environ["KEMO_RELATED"])
    if not isinstance(paths, list) or (paths and os.environ["KEMO_MODE"] not in {"scoped", "standard"}):
        raise ValueError("Invalid frontend plan")
    return subprocess.call(frontend_command(tuple(paths)), cwd=WEB)


def check_evidence(directory: Path, *, scoped: bool = False) -> None:
    rows = ["| Backend gate | Passed | Skipped |", "|---|---:|---:|"]
    gates = ("backend",) if scoped else ("stop", "backend", "protocol", "templates")
    for gate in gates:
        result = junit(directory / f"ci-{gate}.xml")
        if not result["passed"] or result["failed"]:
            raise ValueError(f"{gate}: no successful tests or failures recorded")
        rows.append(f"| {gate} | {result['passed']} | {result['skipped']} |")
    print("\n".join(rows))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as out:
            print("\n".join(rows), file=out)


if __name__ == "__main__":
    if sys.argv[1:] == ["plan"]:
        plan_job()
    elif sys.argv[1:] == ["backend"]:
        raise SystemExit(run_backend())
    elif sys.argv[1:] == ["frontend"]:
        raise SystemExit(run_frontend())
    elif sys.argv[1:] == ["evidence"]:
        check_evidence(ROOT / "tmp", scoped=os.environ["KEMO_MODE"] == "scoped")
    else:
        raise SystemExit("Expected plan, backend, frontend or evidence")
