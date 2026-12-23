from __future__ import annotations

import subprocess

import pytest

from tests.validation.selection import AREAS, ROOT, changed_paths, choose, ci_plan, local_plan, targets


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
    assert {(row["os"], row["python-version"]) for row in plan["matrix"]["include"]} == {
        (f"{os}-latest", version) for os in ("ubuntu", "windows") for version in ("3.10", "3.13")
    } | {("ubuntu-latest", "3.12")}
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
    assert main == ordinary
    assert main["mode"] == "scoped" and not main["stress"]
    assert "tests/deploy/test_documentation.py" in main["targets"]
    shell = ci_plan({"plugins/shell/tool.py"}, "pull_request", "refs/pull/1/merge")
    matrix = shell["matrix"]["include"]
    assert any(row["os"] == "windows-latest" for row in matrix)
    assert any(row["python-version"] == "3.10" for row in matrix)
    assert shell["stress"]


def test_quick_feedback_cannot_narrow_the_real_gate_or_drop_known_changes():
    paths = {"unknown.py", "plugins/todo/tool.py", "web/frontend/src/components/RunTodoCard.tsx"}
    local = local_plan("quick", paths)
    assert local.mode == "feedback" and "incomplete" in local.reason
    assert "tests/cards/test_run_todo.py" in targets(local)
    assert local.frontend and local.related
    assert local_plan("standard", paths).mode == "full"
    assert ci_plan(paths, "push", "refs/heads/main")["mode"] == "full"
    assert local_plan("quick", None).mode == "full"
    assert not local_plan("quick", paths | {"web/frontend/package.json"}).related


def test_scoped_only_for_static_inputs_and_never_for_prompts_or_changed_backend_tests():
    for name in ("agents.md", "knowledge/global/runtime/context-window-policy.md",
                 "tests/cron/test_cron_retry.py", "cron/service.py"):
        plan = ci_plan({"store/README.md", name}, "push", "refs/heads/main")
        assert plan["mode"] == "standard"
        assert "tests/core/contracts" in plan["targets"]
    licenses = {"web/frontend/public/licenses/manifest.json"}
    plan = ci_plan(licenses, "pull_request", "refs/pull/2/merge")
    assert plan["mode"] == "scoped" and plan["frontend"] and plan["licenses"]
    assert "src/pages/LicensesSettings.test.tsx" in plan["related"]
    assert "tests/deploy/test_license_assets.py" in plan["targets"]
    assert ci_plan(licenses | {"requirements.txt"}, "push", "refs/heads/main")["mode"] == "full"


def test_related_vitest_unions_guards_and_falls_back_for_shared_or_removed_files():
    files = {"web/frontend/src/components/RunTodoCard.module.css", "web/frontend/src/market/Advanced.tsx"}
    plan = ci_plan(files, "push", "refs/heads/main")
    assert plan["mode"] == "scoped" and plan["frontend"] and not plan["licenses"]
    assert {"src/components/RunTodoCard.test.tsx", "src/market/Market.test.tsx",
            "src/market/Advanced.tsx"} <= set(plan["related"])
    for path in ("src/market/missing.tsx", "src/test/setup.ts", "src/api/client.ts", "index.html"):
        wide = ci_plan(files | {"web/frontend/" + path}, "push", "refs/heads/main")
        assert wide["frontend"] and not wide["related"]
    assert not ci_plan(files, "workflow_dispatch", "refs/heads/main")["related"]


def test_heavy_boundaries_still_run_for_relevant_changes():
    for path, heavy in (("plugins/todo/tool.py", "tests/cards/test_unlimited_run.py"),
                        ("plugins/attach_media/tool.py", "tests/plugins/test_attach_media.py")):
        assert heavy not in targets(choose("quick", {path}))
        assert heavy in targets(choose("standard", {path}))
    assert "tests/store" in targets(choose("standard", {"store/runtime/catalog.py"}))


def test_bridge_changes_require_both_runtime_and_upgrade_contracts():
    from tests.validation.selection import backend_args
    for paths in (None, {"expand/global/kemo_bridge/mobile_api.py"}):
        plan = ci_plan(paths, "push", "refs/heads/kemo-preview")
        args = backend_args(plan["targets"])
        assert "expand/global/kemo_bridge/tests" in args and "--require-bridge" in args
        assert "tests" in args or "tests/update_restart/test_update_modules.py" in args
    assert "--require-bridge" not in backend_args(["tests/cron"])
