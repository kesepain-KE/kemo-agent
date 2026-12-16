"""Impact selection is deliberately an allowlist, not a list of known risks."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import re
import subprocess
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
RULES = yaml.safe_load(Path(__file__).with_name("suites.yaml").read_text("utf-8"))
AREAS = RULES["areas"]
MODES = ("quick", "standard", "full")
STOP = "tests/core/test_run_stop.py"
WIRE = "tests/contracts/kemo_v2"
TEMPLATES = "tests/template_tests"
SEPARATE = (STOP, WIRE, TEMPLATES, "tests/contracts/kemo_v1")
HIGH_RISK = ("tests/validation/", "tests/support/", "tests/core/contracts/", "tests/persistence/",
             "tests/contracts/", "tests/template_tests/", "run/memory/sqlite", "run/memory/store.py",
             "run/memory/schema_", "cron/scheduler.py", "web/frontend/src/api/")


def backend_args(paths: list[str]) -> list[str]:
    return [*paths, *(f"--ignore={p}" for p in SEPARATE)]


def changed_paths(root: Path = ROOT, base: str | None = None, *, merge_base: bool = False) -> set[str] | None:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE, timeout=30)

    def names(*args: str) -> set[str]:
        return set(git(*args).decode("utf-8").split("\0")) - {""}

    try:
        diff = ("diff", "--no-renames", "--name-only", "-z")
        files = names(*diff, "--cached", "HEAD", "--") | names(*diff, "--")
        files.update(names("ls-files", "-z", "--others", "--exclude-standard"))
        if base is not None:
            rev = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip()
            if merge_base:
                rev = git("merge-base", rev, "HEAD").decode().strip()
            files.update(names(*diff, rev, "HEAD", "--"))
        return files
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


@dataclass(frozen=True)
class Plan:
    mode: str
    areas: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    reason: str = ""


def _matches(path: str, pattern: str) -> bool:
    return fnmatchcase(path, pattern + "*" if pattern.endswith("/") else pattern)


def choose(suite: str, files: set[str] | None) -> Plan:
    if suite == "core":
        return Plan("quick", reason="explicit core only")
    if suite in AREAS:
        return Plan("targeted", (suite,))
    if suite not in MODES:
        raise ValueError(suite)
    if suite == "full" or files is None:
        return Plan("full", reason="requested" if suite == "full" else "diff unavailable")
    areas, tests = set(), set()
    for path in sorted(files):
        if (path.startswith(HIGH_RISK) or path.endswith("/conftest.py")
                or not re.fullmatch(r"[\w./ -]+", path) or ".." in path.split("/")):
            return Plan("full", reason="shared infrastructure")
        if re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", path) and (ROOT / path).is_file():
            tests.add(path)
            continue
        matched = {name for name, rule in AREAS.items() if any(_matches(path, p) for p in rule["paths"])}
        if not matched:
            return Plan("full", reason="unmapped changes")
        areas.update(matched)
    return Plan(suite, tuple(sorted(areas)), tuple(sorted(tests)), "changed files" if files else "clean tree")


def targets(plan: Plan) -> list[str]:
    if plan.mode == "full":
        return ["tests"]
    levels = ["quick"] if plan.mode == "quick" else ["quick", "standard"]
    selected = set(plan.tests)
    for level in levels:
        if plan.mode != "targeted":
            selected.update(RULES[level])
        for area in plan.areas:
            selected.update(AREAS[area][level])
    return sorted(p for p in selected if not any(
        p.startswith((parent + "/", parent + "::")) for parent in selected
    ))


def ci_plan(files: set[str] | None, event: str, ref: str) -> dict[str, Any]:
    main = ref == "refs/heads/main"
    force = event not in {"push", "pull_request"} or ref.startswith("refs/tags/")
    plan = choose("full" if force else "standard", files)
    full = plan.mode == "full"
    windows = main or full or any(AREAS[a].get("windows") for a in plan.areas) or bool(plan.tests)
    compat = full or any(p.endswith(".py") for p in files or ())
    matrix = [{"os": "ubuntu-latest", "python-version": "3.13"}]
    if windows:
        matrix.append({"os": "windows-latest", "python-version": "3.13"})
    if compat:
        matrix.append({"os": "ubuntu-latest", "python-version": "3.10"})
    if full:
        matrix.append({"os": "windows-latest", "python-version": "3.10"})
    return {
        "targets": targets(plan),
        "mode": plan.mode, "matrix": {"include": matrix},
        "frontend": main or full or "frontend" in plan.areas,
        "licenses": main or full,
        "stress": main or full or any(AREAS[a].get("stress") for a in plan.areas),
    }
