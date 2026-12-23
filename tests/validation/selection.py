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
    # Only repository-owned constants may add a target outside tests/.
    selected = list(paths)
    if "tests" in paths or "tests/expand" in paths:
        selected.extend(["expand/global/kemo_bridge/tests", "--require-bridge"])
    return [*selected, "-p", "tests.validation.pytest_gate", *(f"--ignore={p}" for p in SEPARATE)]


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
    related: tuple[str, ...] = ()

    @property
    def light(self) -> bool:
        return (self.mode in {"quick", "standard", "targeted"} and bool(self.areas)
                and not self.tests and set(self.areas) <= {"readme", "frontend", "licenses"})

    @property
    def frontend(self) -> bool:
        return self.mode == "full" or bool({"frontend", "licenses"}.intersection(self.areas))


def _matches(path: str, pattern: str) -> bool:
    return fnmatchcase(path, pattern + "*" if pattern.endswith("/") else pattern)


def related_files(files: set[str]) -> tuple[str, ...]:
    """Empty means full Vitest, never skip. Use only real paths under src/."""
    prefix = "web/frontend/src/"
    selected = set()
    for path in files:
        if path.startswith("web/frontend/public/licenses/"):
            selected.add("pages/LicensesSettings.test.tsx")
        elif path.startswith("web/frontend/"):
            name = path.removeprefix(prefix)
            guards = [test for pattern, tests in RULES["related"].items()
                      if _matches(name, pattern) for test in tests]
            if not guards or not name.endswith((".ts", ".tsx", ".module.css")):
                return ()
            if not (ROOT / path).is_file():
                return ()
            selected.update(guards)
            if name not in RULES["leaves"]:
                selected.add(name)
    if len(selected) > 32 or not all((ROOT / prefix / name).is_file() for name in selected):
        return ()
    return tuple("src/" + name for name in sorted(selected))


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
                or (path.startswith("web/frontend/src/") and not path.endswith((".ts", ".tsx", ".css")))
                or not re.fullmatch(r"[\w./ -]+", path) or ".." in path.split("/")):
            return Plan("full", reason="shared infrastructure")
        if re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", path) and (ROOT / path).is_file():
            tests.add(path)
            continue
        matched = {name for name, rule in AREAS.items() if any(_matches(path, p) for p in rule["paths"])}
        if not matched:
            return Plan("full", reason="unmapped changes")
        areas.update(matched)
    return Plan(suite, tuple(sorted(areas)), tuple(sorted(tests)),
                "changed files" if files else "clean tree", related_files(files))


def local_plan(suite: str, files: set[str] | None) -> Plan:
    """Local feedback is not a gate. Never turn an unreadable diff into success."""
    plan = choose(suite, files)
    if suite != "quick" or plan.mode != "full" or not files:
        return plan
    known = {p for p in files if choose("quick", {p}).mode != "full"}
    partial = choose("quick", known)
    areas = set(partial.areas)
    if any(p.startswith("web/frontend/") for p in files):
        areas.add("frontend")
    return Plan("feedback", tuple(sorted(areas)), partial.tests,
                f"incomplete: {len(files - known)} paths require full; run standard or full",
                partial.related if not any(p.startswith("web/frontend/") for p in files - known) else ())


def targets(plan: Plan) -> list[str]:
    if plan.mode == "full":
        return ["tests"]
    levels = ["quick"] if plan.mode in {"quick", "feedback"} else ["quick", "standard"]
    selected = set(plan.tests)
    for level in levels:
        if plan.mode != "targeted" and not plan.light:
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
    windows = (main and not plan.light) or full or any(AREAS[a].get("windows") for a in plan.areas) or bool(plan.tests)
    compat = full or any(p.endswith(".py") for p in files or ())
    matrix = [{"os": "ubuntu-latest", "python-version": "3.13"}]
    if windows:
        matrix.append({"os": "windows-latest", "python-version": "3.13"})
    if compat:
        matrix.append({"os": "ubuntu-latest", "python-version": "3.10"})
    if full:
        matrix.append({"os": "windows-latest", "python-version": "3.10"})
        matrix.append({"os": "ubuntu-latest", "python-version": "3.12"})
    return {
        "targets": targets(plan),
        "mode": "scoped" if plan.light else plan.mode, "matrix": {"include": matrix},
        "frontend": plan.frontend, "related": list(plan.related),
        "licenses": full or "licenses" in plan.areas,
        "stress": full or "tests/core/test_runtime_features.py" in plan.tests or any(AREAS[a].get("stress") for a in plan.areas),
    }
