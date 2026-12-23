"""Named stages shared by the local runner and CI. No cached result grants a gate."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any
import xml.etree.ElementTree as ET

from .selection import ROOT, STOP, TEMPLATES, WIRE, Plan, backend_args, targets

PY = sys.executable
WEB = ROOT / "web/frontend"
LOCAL = "开发临时目录/test_kemo"
DIST = LOCAL + "/deployment_distribution"


@dataclass(frozen=True)
class Stage:
    name: str
    command: tuple[str, ...]
    cwd: Path = ROOT
    reporter: str = ""


def _node(name: str) -> str:
    return shutil.which(name + (".cmd" if os.name == "nt" else "")) or name


def _pytest(name: str, *paths: str) -> Stage:
    watchdog = () if "tests.validation.pytest_gate" in paths else ("-p", "tests.validation.pytest_gate")
    return Stage(name, (PY, "-m", "pytest", "-q", *watchdog, *paths), reporter="pytest")


def frontend_command(related: tuple[str, ...]) -> tuple[str, ...]:
    if not related:
        return (_node("npm"), "test")
    for path in related:
        if not path.startswith("src/") or ".." in path or not (WEB / path).is_file():
            raise ValueError("Invalid Vitest related path")
    mode = ("run",) if all(p.endswith((".test.ts", ".test.tsx")) for p in related) else ("related", "--run")
    return (_node("node"), "node_modules/vitest/vitest.mjs", *mode, *related)


def stages(plan: Plan, files: set[str] | None = None) -> list[Stage]:
    full = plan.mode == "full"
    standard = plan.mode in ("standard", "full") and not plan.light
    result = [
        Stage("syntax", (PY, "-m", "tests.validation.syntax")),
        Stage("version_check", (PY, ".github/scripts/check_versions.py")),
        Stage("repository_hygiene", (PY, ".github/scripts/check_repository_hygiene.py")),
        Stage("manual_contract", (PY, ".github/scripts/check_agents_manual.py")),
        Stage("git_diff_check", ("git", "diff", "--check")),
        Stage("git_staged_diff_check", ("git", "diff", "--cached", "--check")),
    ]
    paths = targets(plan)
    if standard or "shell" in plan.areas or STOP in paths:
        result.append(_pytest("stop", STOP))
        paths = [p for p in paths if p != STOP]
    if standard and (ROOT / LOCAL).is_dir():
        result.append(_pytest("test_kemo", LOCAL, f"--ignore={DIST}"))
    if paths:
        result.append(_pytest("backend_tests", *backend_args(paths)))
    if standard:
        result += [_pytest("shared_wire_contract", WIRE), _pytest("template_contracts", TEMPLATES)]
    typed: list[str] = []
    if not standard and not plan.light:
        typed = sorted({p.split("::")[0] for p in paths} | {
            p for p in files or () if p.endswith(".py") and (ROOT / p).is_file()
        })
    if not plan.light:
        result.append(Stage("python_types", (_node("npx"), "--yes", "pyright@1.1.414", "--pythonpath", PY, *typed)))
    if plan.frontend:
        npm = _node("npm")
        result += [
            Stage("frontend_tests", frontend_command(plan.related), WEB, "vitest"),
            Stage("frontend_build", (npm, "run", "build"), WEB),
            Stage("release_tree", (PY, "-B", "deploy/pack.py", "--check-release")),
        ]
        if full and (ROOT / DIST).is_dir():
            result.append(_pytest("distribution_acceptance", DIST))
    return result


def select_stages(all_stages: list[Stage], only: list[str]) -> list[Stage]:
    if not only:
        return all_stages
    wanted = set(only)
    if wanted & {"release_tree", "distribution_acceptance"}:
        wanted.update({"frontend_build", "release_tree"})
    missing = wanted - {stage.name for stage in all_stages}
    if missing:
        raise ValueError(f"Stage not in this plan: {sorted(missing)}")
    return [s for s in all_stages if s.name in wanted]


def junit(path: Path) -> dict[str, Any]:
    cases = list(ET.parse(path).iter("testcase"))
    def name(case: ET.Element) -> str:
        return case.get("classname", "") + "::" + case.get("name", "")
    failures = [name(c) for c in cases if c.find("failure") is not None or c.find("error") is not None]
    skipped = sum(c.find("skipped") is not None for c in cases)
    slow = sorted(((float(c.get("time", "0")), name(c)) for c in cases), reverse=True)
    return {
        "passed": len(cases) - skipped - len(failures), "failed": len(failures), "skipped": skipped,
        "failures": failures[:20],
        "slowest_tests": [{"name": n, "duration_seconds": t} for t, n in slow[:10]],
    }


def _stop_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        import signal
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def run_stage(stage: Stage, directory: Path, timeout: float) -> dict[str, Any]:
    log = directory / (stage.name + ".log")
    xml = log.with_suffix(".xml")
    command = list(stage.command)
    if stage.reporter == "pytest":
        command.extend(["--durations=12", f"--junitxml={xml}"])
    elif stage.reporter == "vitest":
        if command[-1] == "test":
            command.append("--")
        command.extend(["--reporter=junit", f"--outputFile={xml}"])
    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    env.pop("PYTHONPATH", None)
    env.pop("PYTEST_ADDOPTS", None)
    started = time.monotonic()
    row: dict[str, Any] = {"name": stage.name, "log_path": str(log), "status": "failed"}
    with log.open("wb") as output:
        try:
            with subprocess.Popen(
                command, cwd=stage.cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
            ) as proc:
                try:
                    row["returncode"] = proc.wait(timeout)
                except BaseException:
                    _stop_tree(proc)
                    raise
            if stage.reporter:
                row.update(junit(xml))
                row["junit_path"] = str(xml)
            if row["returncode"] == 0 and (not stage.reporter or (row["passed"] > 0 and not row["failed"])):
                row["status"] = "passed"
        except subprocess.TimeoutExpired:
            row["status"] = "timed_out"
        except (OSError, ET.ParseError, ValueError) as exc:
            output.write(f"\n{exc}\n".encode("utf-8"))
    row["duration_seconds"] = round(time.monotonic() - started, 3)
    return row


def execute(suite: str, plan: Plan, selected: list[Stage], *, partial: bool, directory: Path,
            timeout: float, report: Path) -> int:
    started = time.monotonic()
    results: list[dict[str, Any]] = []
    data: dict[str, Any] = {
        "version": json.loads((ROOT / "version.json").read_text("utf-8"))["version"],
        "suite": suite, "mode": plan.mode, "areas": plan.areas, "reason": plan.reason,
        "requires_full": plan.mode == "feedback", "related": plan.related,
        "expected_stages": [s.name for s in selected], "results": results, "release_ready": False,
    }
    report.parent.mkdir(parents=True, exist_ok=True)

    def save(status: str) -> None:
        data["status"] = status
        data["duration_seconds"] = round(time.monotonic() - started, 3)
        for key in ("passed", "failed", "skipped"):
            data[key] = sum(row.get(key, 0) for row in results)
        report.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")

    print(f"Report: {report}", flush=True)
    save("running")
    for stage in selected:
        print(f"[start] {stage.name}", flush=True)
        try:
            row = run_stage(stage, directory, timeout)
        except KeyboardInterrupt:
            save("cancelled")
            raise
        results.append(row)
        print(f"[{row['status']}] {stage.name} ({row['duration_seconds']}s)", flush=True)
        if row["status"] != "passed":
            save("failed")
            print(f"Inspect: {row['log_path']}", *row.get("failures", [])[:5], sep="\n")
            return 1
        save("running")
    data["release_ready"] = (
        suite == plan.mode == "full" and not partial and selected == stages(plan)
        and any(s.name == "distribution_acceptance" for s in selected)
    )
    save("passed")
    print(f"{data['passed']} tests passed, {data['skipped']} skipped; {len(results)} stages passed; local release_ready={data['release_ready']}")
    if plan.mode == "feedback":
        print(f"Quick feedback only; {plan.reason}")
    return 0
