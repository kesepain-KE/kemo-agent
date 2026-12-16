from __future__ import annotations

import subprocess

import pytest

from tests.validation.selection import AREAS, ROOT, changed_paths, choose, ci_plan, targets


def test_real_diff_includes_commit_index_worktree_untracked_and_both_rename_paths(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "test")
    git("config", "commit.gpgsign", "false")
    for f in ("old.py", "lost.py", "a.py", "undo.py"):
        (tmp_path / f).write_text("initial", "utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    git("branch", "topic")
    (tmp_path / "base-only.py").touch()
    git("add", ".")
    git("commit", "-m", "base advances")
    git("branch", "advanced-base")
    git("checkout", "topic")
    git("mv", "old.py", "new.py")
    git("commit", "-m", "rename")
    (tmp_path / "undo.py").write_text("stage", "utf-8")
    git("add", "undo.py")
    (tmp_path / "undo.py").write_text("initial", "utf-8")
    (tmp_path / "a.py").write_text("new", "utf-8")
    (tmp_path / "lost.py").unlink()
    (tmp_path / "新 文件.py").touch()
    local = {"lost.py", "a.py", "undo.py", "新 文件.py"}
    assert changed_paths(tmp_path) == local
    assert changed_paths(tmp_path, "HEAD^") == local | {"old.py", "new.py"}
    assert changed_paths(tmp_path, "advanced-base", merge_base=True) == local | {"old.py", "new.py"}
    assert changed_paths(tmp_path, "advanced-base") == local | {"old.py", "new.py", "base-only.py"}
    assert changed_paths(tmp_path, "not-a-revision") is None


@pytest.mark.parametrize("paths", [
    None, {"new_engine/x.py"}, {"tests/validation/selection.py"}, {".github/workflows/ci.yml"},
    {"config/global_config.yaml"}, {"web/frontend/package-lock.json"}, {"run/cards/store.py"},
    {"tests/removed.py"}, {"tests/name\n--help.py"}, {"web/services/auth.py"},
])
def test_not_known_safe_means_full_matrix(paths):
    assert choose("quick", paths).mode == "full"
    plan = ci_plan(paths, "pull_request", "refs/pull/1/merge")
    assert len(plan["matrix"]["include"]) == 4
    assert plan["frontend"] and plan["licenses"] and plan["stress"]


def test_decisions_are_union_not_first_match_and_not_repeated():
    paths = {"plugins/shell/tool.py", "run/context/policy.py", "tests/cards/test_adaptive_context.py"}
    plan = choose("quick", paths)
    assert plan.mode == "quick"
    selected = targets(plan)
    assert "tests/plugins/test_shell_terminal.py" in selected
    assert selected.count("tests/cards/test_adaptive_context.py") == 1
    assert "tests" not in selected
    memory = targets(choose("standard", {"run/memory/extraction.py", "tests/memory/test_memory_domains.py"}))
    assert memory.count("tests/memory") == 1
    assert "tests/memory/test_memory_domains.py" not in memory


def test_clean_is_different_from_unknown_and_targets_exist():
    assert choose("quick", set()).mode == "quick"
    for suite in ("quick", "standard", *AREAS):
        paths = targets(choose(suite, set()))
        assert paths and all((ROOT / p.split("::")[0]).exists() for p in paths)
        if suite in ("quick", "standard", "context"):
            assert any("adaptive_context" in p for p in paths)


def test_ci_matrix_matches_event_and_platform_risk():
    docs = {"readme.md"}
    ordinary = ci_plan(docs, "push", "refs/heads/dev")
    assert len(ordinary["matrix"]["include"]) == 1
    assert not ordinary["frontend"] and not ordinary["licenses"]
    for event, ref in (("push", "refs/tags/v2.3.0"), ("workflow_dispatch", "refs/heads/dev")):
        assert ci_plan(docs, event, ref)["mode"] == "full"
    main = ci_plan(docs, "push", "refs/heads/main")
    assert main["mode"] == "standard" and main["frontend"] and main["licenses"]
    shell = ci_plan({"plugins/shell/tool.py"}, "pull_request", "refs/pull/1/merge")
    matrix = shell["matrix"]["include"]
    assert any(row["os"] == "windows-latest" for row in matrix)
    assert any(row["python-version"] == "3.10" for row in matrix)
    assert shell["stress"]
