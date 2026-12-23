from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.validation import runner
from tests.validation.ci import check_evidence, plan_job
from tests.validation.runner import Stage, execute, run_stage, select_stages, stages
from tests.validation.selection import ROOT, SEPARATE, STOP, backend_args, choose
from tests.validation.syntax import check


def test_syntax_finds_untracked_agent_before_import(tmp_path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    source = tmp_path / "agents" / "broken.py"
    source.parent.mkdir()
    source.write_text('raise ValueError("缺失引号)', "utf-8")
    with pytest.raises(SyntaxError, match="broken.py"):
        check(tmp_path)
    source.write_text('raise ValueError("不可执行")', "utf-8")
    check(tmp_path)


def test_ci_missing_base_selects_full_without_silently_skipping_jobs(monkeypatch, tmp_path):
    out = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/topic")
    monkeypatch.delenv("KEMO_BASE", raising=False)
    plan_job()
    result = dict(line.split("=", 1) for line in out.read_text("utf-8").splitlines())
    assert result["mode"] == "full" and json.loads(result["targets"]) == ["tests"]
    matrix = json.loads(result["matrix"])["include"]
    assert len(matrix) == 5 and {"os": "ubuntu-latest", "python-version": "3.12"} in matrix
    assert result["licenses"] == result["frontend"] == result["stress"] == "true"


def test_backend_separates_mandatory_gates_and_does_not_drop_changed_stop_test():
    full = stages(choose("full", None))
    backend = next(s for s in full if s.name == "backend_tests")
    assert list(backend.command[4:]) == backend_args(["tests"])
    for path in SEPARATE:
        assert f"--ignore={path}" in backend.command
        count = sum(path in s.command for s in full)
        assert count == (0 if "kemo_v1" in path else 1)
    quick = stages(choose("quick", {STOP}))
    assert sum(STOP in s.command for s in quick) == 1


def test_resume_rebuilds_before_distribution_and_refuses_unknown_stage():
    full = stages(choose("full", None))
    if not any(s.name == "distribution_acceptance" for s in full):
        full.append(Stage("distribution_acceptance", ("placeholder",)))
    assert [s.name for s in select_stages(full, ["distribution_acceptance"])] == [
        "frontend_build", "release_tree", "distribution_acceptance",
    ]
    with pytest.raises(ValueError):
        select_stages(full, ["typo"])


@pytest.mark.parametrize(("suite", "partial", "expected"), [
    ("quick", False, False), ("standard", False, False), ("full", True, False), ("full", False, True),
])
def test_only_explicit_complete_run_can_qualify(tmp_path, monkeypatch, suite, partial, expected):
    # Isolate expensive external stages, not the runner, outcome or report.
    ok = Stage("distribution_acceptance", (sys.executable, "-c", "pass"))
    monkeypatch.setattr(runner, "stages", lambda plan: [ok])
    report = tmp_path / "report.json"
    assert execute(suite, choose(suite, None), [ok], partial=partial, directory=tmp_path,
                   timeout=10, report=report) == 0
    assert json.loads(report.read_text("utf-8"))["release_ready"] is expected


def test_real_pytest_failure_is_diagnostic_and_stops_build(tmp_path):
    test = tmp_path / "test_boundary.py"
    test.write_text(
        'import pytest\ndef test_ok(): pass\ndef test_skip(): pytest.skip()\n'
        'def test_loss(): assert 1 == 2, "private diagnostic"\n', "utf-8",
    )
    stage = Stage("probe", (sys.executable, "-m", "pytest", "-q", test.name), tmp_path, "pytest")
    next_stage = Stage("frontend_build", (sys.executable, "-c", "pass"))
    report = tmp_path / "report.json"
    assert execute("full", choose("full", None), [stage, next_stage], partial=False,
                   directory=tmp_path, timeout=30, report=report) == 1
    data = json.loads(report.read_text("utf-8"))
    assert (data["passed"], data["failed"], data["skipped"]) == (1, 1, 1)
    assert data["status"] == "failed" and not data["release_ready"]
    assert len(data["results"]) == 1 and "test_loss" in data["results"][0]["failures"][0]
    assert "private diagnostic" not in report.read_text("utf-8")
    assert "private diagnostic" in Path(data["results"][0]["log_path"]).read_text("utf-8")


def test_all_skipped_or_missing_evidence_cannot_pass(tmp_path):
    (tmp_path / "test_skip.py").write_text("import pytest\ndef test_skip(): pytest.skip()", "utf-8")
    probe = Stage("skip", (sys.executable, "-m", "pytest", "-q", "test_skip.py"), tmp_path, "pytest")
    skipped = run_stage(probe, tmp_path, 30)
    assert skipped["returncode"] == 0 and skipped["skipped"] == 1 and skipped["status"] == "failed"
    missing = Stage("missing", (sys.executable, "-c", "pass"), ROOT, "pytest")
    assert run_stage(missing, tmp_path, 10)["status"] == "failed"
    for gate in ("stop", "backend", "templates"):
        (tmp_path / f"ci-{gate}.xml").write_text('<testsuite><testcase name="ok"/></testsuite>', "utf-8")
    (tmp_path / "ci-protocol.xml").write_bytes((tmp_path / "skip.xml").read_bytes())
    with pytest.raises(ValueError, match="protocol"):
        check_evidence(tmp_path)


def test_timeout_is_not_success(tmp_path):
    sleeping = Stage("sleep", (sys.executable, "-c", "import time; time.sleep(30)"))
    assert run_stage(sleeping, tmp_path, 0.1)["status"] == "timed_out"


def test_light_plans_keep_business_checks_and_the_real_build():
    docs = {s.name for s in stages(choose("standard", {"readme.md"}))}
    assert {"syntax", "manual_contract", "backend_tests"} <= docs
    assert docs.isdisjoint({"stop", "test_kemo", "python_types", "frontend_tests"})
    web = {s.name: s for s in stages(choose("standard", {"web/frontend/src/market/Installed.tsx"}))}
    assert "related" in web["frontend_tests"].command
    todo = stages(choose("standard", {"web/frontend/src/components/RunTodoCard.module.css"}))
    command = next(s.command for s in todo if s.name == "frontend_tests")
    assert "run" in command and "src/components/RunTodoCard.test.tsx" in command
    assert {"frontend_build", "release_tree"} <= web.keys()
    runtime = {s.name for s in stages(choose("standard", {"cron/service.py"}))}
    assert {"stop", "shared_wire_contract", "template_contracts", "python_types"} <= runtime


def test_scoped_evidence_still_requires_actual_backend_passes(tmp_path):
    with pytest.raises(FileNotFoundError):
        check_evidence(tmp_path, scoped=True)
    xml = tmp_path / "ci-backend.xml"
    xml.write_text('<testsuite><testcase name="skip"><skipped/></testcase></testsuite>', "utf-8")
    with pytest.raises(ValueError, match="backend"):
        check_evidence(tmp_path, scoped=True)
    xml.write_text('<testsuite><testcase name="ok"/></testsuite>', "utf-8")
    check_evidence(tmp_path, scoped=True)
    with pytest.raises(FileNotFoundError):
        check_evidence(tmp_path)
