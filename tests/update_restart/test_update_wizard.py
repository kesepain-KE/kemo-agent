"""Exercise the terminal contract and real file transactions in an isolated installation."""

from __future__ import annotations

import builtins
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from update import cli, core, transaction
from update._utils import UpdateError
from update.config_plan import GLOBAL_CONFIG
from update.constants import MODULES
from update.wizard_engine import BASELINE


def write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def version(value: str) -> dict:
    return {"version": value, "components": {name: {"version": value} for name in MODULES}}


@pytest.fixture
def source_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root, source = tmp_path / "installed", tmp_path / "source"
    write(root, "version.json", json.dumps(version("2.2.0")))
    write(source, "version.json", json.dumps(version("2.2.1")))
    write(root, GLOBAL_CONFIG, "schema_version: 1 # local\nmodel: old\n")
    write(source, GLOBAL_CONFIG, "schema_version: 1\nmodel: default\nretries: 3\n")
    for dirname in (*core.DIRECTORIES, "message", "knowledge/global", "agents/_runtime", "plugins"):
        write(source, f"{dirname}/example.py", "# updated source\n")
    for name in (*core.FILES, *core.REGISTER_FILES, "readme.md", "agents/__init__.py"):
        write(source, name, "# release\n")
    for folder, files, _, _ in core.BUILTIN_GLOBAL_EXPANDS:
        for name in (*files, "input_data.md"):
            write(source, f"{folder}/{name}", "# release\n")
        write(source, f"{folder}/module.yaml", "name: release\ninput_open: false\n")
    write(source, "cron/scheduler.py", "# updated source\n")
    write(source, "cron/task_cron_system/sentinel.json", '{"time": "09:00"}')
    write(source, "web/frontend/package.json", '{"scripts": {"build": "node build.js"}}')
    write(source, "web/frontend/package-lock.json", "{}")
    write(source, "web/frontend/build.js", "// new source")
    monkeypatch.setattr(cli, "_print_platform_warning", Mock())
    monkeypatch.setattr(cli, "require_commands", Mock())
    monkeypatch.setattr(cli, "require_stopped_runtime", Mock())
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    monkeypatch.setattr(cli, "refresh_dependencies", Mock())
    return root, source


@pytest.fixture
def installation(source_pair, monkeypatch):
    root, source = source_pair
    monkeypatch.setattr(cli, "_load_remote_for_run", lambda *args, **kwargs: (version("2.2.1"), source))
    monkeypatch.setattr(cli, "source_revision", lambda source: "isolated-commit")
    return root, source


@pytest.fixture
def separate_install(source_pair, monkeypatch):
    root, source = source_pair
    for folder, number in ((root, "2.2.0"), (source, "2.2.1")):
        write(folder, "version.json", json.dumps({"name": "kemo-agent", **version(number)}))
    for name in ("update.py", "start_web.py", "update/cli.py"):
        write(root, name, "# previous source\n")
    monkeypatch.setattr(cli, "ROOT", source)
    monkeypatch.setattr(cli, "build_web_frontend", Mock())
    monkeypatch.setattr("update.wizard_engine._resolve_npm_command", lambda: "npm")
    monkeypatch.setattr(cli, "clone_latest", Mock(side_effect=AssertionError("remote clone")))
    monkeypatch.setattr(cli, "load_remote_version_document", Mock(side_effect=AssertionError("remote fetch")))
    return root, source


@pytest.mark.parametrize("case", [
    "relative", "missing", "same", "ancestor", "child", "incomplete", "foreign", "npm", "docker", "release",
])
def test_target_root_rejects_invalid_installations(separate_install, case, monkeypatch, capsys):
    root, source = separate_install
    path = {"relative": Path("relative"), "missing": root.parent / "missing", "same": source,
            "ancestor": source.parent, "child": source / "run"}.get(case, root)
    if case == "incomplete":
        (root / "update.py").rename(root / "other.py")
    if case == "foreign":
        write(root, "version.json", json.dumps({"name": "other", **version("2.2.0")}))
    if case in {"npm", "docker", "release"}:
        write(root, ".kemo-install.json", json.dumps({"install_kind": case}))
    before = tree(root)
    monkeypatch.setattr(cli, "clone_verified", Mock(side_effect=AssertionError("invalid target")))
    assert cli.main(["--target-root", str(path), "--yes"]) == 1
    assert "未写入" in capsys.readouterr().err
    assert tree(root) == before


@pytest.mark.parametrize("suffix", ["", "inner"])
def test_target_root_protects_update_backups(separate_install, suffix, monkeypatch, capsys):
    root, _ = separate_install
    backup = root.parent / "other/.backups/update-20261223-101910-158400" / suffix
    shutil.copytree(root, backup)
    before = tree(backup)
    snapshot = Mock(side_effect=AssertionError("must reject before source snapshot"))
    monkeypatch.setattr(cli, "clone_verified", snapshot)
    assert cli.main(["--target-root", str(backup), "--yes"]) == 1
    assert "备份" in capsys.readouterr().err
    snapshot.assert_not_called()
    assert tree(backup) == before
    ordinary = root.parent / "other/.backups/restored"
    shutil.copytree(root, ordinary)
    assert cli._target_install(ordinary) == ordinary.resolve()


@pytest.mark.parametrize("option", [
    ["--module", "core"], ["--repo-url", "other"], ["--branch", "main"], ["--remote-version-url", "other"],
])
def test_target_root_rejects_remote_and_partial_updates(tmp_path, option):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(["--target-root", str(tmp_path), *option])
    assert exc.value.code == 2


@pytest.mark.parametrize("mode", ["apply", "dirty", "drift", "replacement", "lock_race"])
def test_target_root_uses_only_verified_local_commit(separate_install, mode, monkeypatch, capsys):
    root, source = separate_install
    write(source, ".gitignore", "run/ignored.py\n")
    for command in (["init", "-q"], ["add", "-f", "."],
                    ["-c", "user.name=fixture", "-c", "user.email=test@example.invalid",
                     "commit", "--no-gpg-sign", "-qm", "fixture"]):
        subprocess.run(["git", *command], cwd=source, check=True, timeout=30)
    write(source, "run/ignored.py", "local-only")
    args = ["--target-root", str(root)]
    before = tree(root)
    if mode == "dirty":
        write(source, "run/example.py", "modified")
        assert cli.main([*args, "--yes", "--overwrite-modified"]) == 1
        assert "本地变更" in capsys.readouterr().err
        assert tree(root) == before
        return
    assert cli.main([*args, "--dry-run"]) == 0
    assert tree(root) == before
    if mode in {"replacement", "lock_race"}:
        hook = "_confirm" if mode == "replacement" else "update_transaction"
        original_hook = getattr(cli, hook)
        original = root.parent / "original"

        def replace_install(*params, **kwargs):
            result = original_hook(*params, **kwargs)
            root.rename(original)
            shutil.copytree(original, root)
            assert not root.samefile(original)
            return result

        monkeypatch.setattr(cli, hook, replace_install)
        assert cli.main([*args, "--yes", "--overwrite-modified"]) == 1
        assert "目标安装" in capsys.readouterr().err
        after = tree(root)
        if mode == "lock_race":
            assert after.pop(".update.lock")
        assert after == tree(original) == before
        return
    if mode == "drift":
        confirm = cli._confirm

        def change_source(*params):
            choice = confirm(*params)
            write(source, "run/example.py", "changed after confirmation")
            return choice

        monkeypatch.setattr(cli, "_confirm", change_source)
        assert cli.main([*args, "--yes", "--overwrite-modified"]) == 1
        assert "本地变更" in capsys.readouterr().err
        assert {k: v for k, v in tree(root).items() if k != ".update.lock"} == before
        assert not (root / ".backups").exists()
        return
    assert cli.main([*args, "--yes"]) == 1
    assert "--overwrite-modified" in capsys.readouterr().err
    assert tree(root) == before
    assert cli.main([*args, "--yes", "--overwrite-modified"]) == 0
    assert not (root / "run/ignored.py").exists()
    assert (root / "run/example.py").read_text() == "# updated source\n"
    assert json.loads((root / "version.json").read_bytes())["version"] == "2.2.1"


def inputs(monkeypatch: pytest.MonkeyPatch, *answers: str) -> Mock:
    read = Mock(side_effect=[*answers, EOFError()])
    monkeypatch.setattr(builtins, "input", read)
    return read


@pytest.mark.parametrize("answers", [
    (),
    ("q",),
    ("invalid", "q"),
])
def test_eof_and_cancel_leave_installation_unmodified(installation, monkeypatch, capsys, answers):
    root, _ = installation
    before = tree(root)
    read = inputs(monkeypatch, *answers)

    assert cli.main(["--module", "core"], root=root) == 0
    assert read.call_count == max(1, len(answers))
    output = capsys.readouterr().out
    assert "Kemo Agent 更新向导" in output and "未修改安装文件" in output
    if answers and answers[0] == "invalid":
        assert "请输入列出的选项" in output
    assert tree(root) == before


def test_normal_enter_updates_without_input_from_executor(installation, monkeypatch, capsys):
    root, _ = installation
    original = (root / GLOBAL_CONFIG).read_bytes()
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 2:
            # The next question is the optional restart, after version commit.
            assert cli.load_local_version_document(root=root)["components"]["core"]["version"] == "2.2.1"
        return ""

    def dependencies(*, root: Path, dry_run: bool) -> None:
        assert len(prompts) == 1
        assert not dry_run
        assert (root / "store/runtime/example.py").is_file()

    monkeypatch.setattr(builtins, "input", answer)
    monkeypatch.setattr(cli, "refresh_dependencies", dependencies)
    import_path = sys.path.copy()
    assert cli.main(["--module", "core"], root=root) == 0
    assert sys.path == import_path
    assert len(prompts) == 2
    assert yaml.safe_load((root / GLOBAL_CONFIG).read_bytes()) == {"schema_version": 1, "model": "old", "retries": 3}
    [backup] = (root / ".backups").iterdir()
    assert (backup / GLOBAL_CONFIG).read_bytes() == original
    assert (root / BASELINE).is_file()
    output = capsys.readouterr().out
    assert "更新完成" in output and "服务尚未启动" in output
    assert "市场用户安装数据" in output and "普通文本日志" in output


def test_no_tty_requires_yes_before_source_lookup(installation, monkeypatch, capsys):
    root, _ = installation
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    untouched = Mock(side_effect=AssertionError("no implicit write authorization"))
    monkeypatch.setattr(cli, "_load_remote_for_run", untouched)
    before = tree(root)

    assert cli.main([], root=root) == 1
    assert "--yes" in capsys.readouterr().err
    untouched.assert_not_called()
    assert tree(root) == before


def test_same_version_enter_does_not_reinstall(installation, monkeypatch, capsys):
    root, _ = installation
    write(root, "version.json", json.dumps(version("2.2.1")))
    before = tree(root)
    read = inputs(monkeypatch, "")

    assert cli.main([], root=root) == 0
    assert "当前已经是目标版本 2.2.1" in capsys.readouterr().out
    read.assert_called_once()
    assert tree(root) == before


@pytest.mark.parametrize("answers, replaced", [
    (("",), False),
    (("apply", ""), False),
    (("apply", "REPLACE", ""), True),
])
def test_replace_needs_explicit_confirmation(installation, monkeypatch, answers, replaced):
    root, source = installation
    original = tree(root)
    inputs(monkeypatch, *answers)

    assert cli.main(["--module", "core", "--config-policy", "replace"], root=root) == 0
    if replaced:
        assert (root / GLOBAL_CONFIG).read_bytes() == (source / GLOBAL_CONFIG).read_bytes()
        [backup] = (root / ".backups").iterdir()
        assert (backup / GLOBAL_CONFIG).read_bytes() == original[GLOBAL_CONFIG]
    else:
        assert tree(root) == original


def test_explicit_overwrite_flag_still_defaults_to_exit_interactively(installation, monkeypatch):
    root, _ = installation
    write(root, "run/example.py", "# local edit\n")
    before = tree(root)
    read = inputs(monkeypatch, "")

    assert cli.main(["--module", "core", "--overwrite-modified"], root=root) == 0
    read.assert_called_once()
    assert tree(root) == before


def test_retention_preview_guards_shortening_even_if_service_environment_overrides(
    installation, monkeypatch, capsys,
):
    root, source = installation
    write(source, GLOBAL_CONFIG, "schema_version: 1\ncron:\n  log_retention_days: 30\n")
    before = tree(root)
    monkeypatch.setenv("KEMO_LOG_RETENTION_DAYS", "7")

    assert cli.main(["--module", "core", "--dry-run"], root=root) == 0
    output = capsys.readouterr().out
    assert "90 天 → 30 天" in output and "KEMO_LOG_RETENTION_DAYS" in output
    assert tree(root) == before
    assert cli.main(["--module", "core", "--yes"], root=root) == 1
    assert "--allow-shorter-log-retention" in capsys.readouterr().err
    assert tree(root) == before
    assert cli.main(["--module", "core", "--yes", "--config-policy", "preserve"], root=root) == 0
    assert (root / GLOBAL_CONFIG).read_bytes() == before[GLOBAL_CONFIG]


def test_confirmed_plan_is_replaced_if_config_changes_before_lock(installation, monkeypatch, capsys):
    root, _ = installation
    calls = 0

    def answer(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            write(root, GLOBAL_CONFIG, "schema_version: 1\nmodel: externally-updated\n")
        else:
            assert not (root / ".backups").exists()
            assert not (root / ".update.maintenance").exists()
            assert not (root / "store/runtime").exists()
        return ""

    def start(root: Path) -> None:
        assert calls == 2

    monkeypatch.setattr(builtins, "input", answer)
    monkeypatch.setattr(cli.wizard, "start_choice", start)
    assert cli.main(["--module", "core"], root=root) == 0
    assert "已停止旧计划" in capsys.readouterr().out
    assert yaml.safe_load((root / GLOBAL_CONFIG).read_bytes())["model"] == "externally-updated"


def test_incomplete_board_rejects_update_before_later_boards_or_writes(installation, monkeypatch, capsys):
    root, source = installation
    (source / "setup.py").rename(source / "withheld-setup.py")
    before = tree(root)
    later = Mock(side_effect=AssertionError("must stop at the incomplete core board"))
    monkeypatch.setattr("update.agents.update", later)

    assert cli.main(["--yes"], root=root) == 1
    assert "core 板块无法生成完整计划" in capsys.readouterr().err
    later.assert_not_called()
    assert tree(root) == before


def test_failed_build_restores_actual_source_config_and_dist_before_migration(installation, monkeypatch, capsys):
    root, source = installation
    write(root, "run/example.py", "# old run\n")
    write(root, "store/runtime/example.py", "# old market runtime\n")
    write(root, "store/data/market.sqlite3", "market fixture")
    write(root, "store/data/users/alice/store_data/plugin/settings.yaml", "local market settings")
    write(root, "users/alice/notes.txt", "local user data")
    write(root, "runtime/web.log", "local log")
    write(root, "operator-note.txt", "unmanaged notes")
    write(root, "web/frontend/dist/index.html", "old dist")
    write(root, "expand/global/kemo_bridge/ui/dist/index.html", "old bridge")
    write(root, "cron/task_cron_system/sentinel.json", '{"time": "08:00", "status": "disabled"}')
    write(root, "expand/global/kemo_gateway_status/module.yaml", "name: old\ninput_open: true\n")
    write(root, "expand/global/kemo_graph/data/kemo_graph_status.json", '{"preview": "old"}')
    write(source, "store/runtime/new.py", "# newly introduced\n")
    before = tree(root)
    monkeypatch.setattr("update.wizard_engine._resolve_npm_command", lambda: "npm")

    def fail(*, root: Path, dry_run: bool) -> None:
        assert not dry_run
        assert (root / "run/example.py").read_text() == "# updated source\n"
        assert (root / "store/runtime/example.py").read_text() == "# updated source\n"
        assert (root / "store/runtime/new.py").is_file()
        assert (root / "README_EN.md").is_file()
        assert yaml.safe_load((root / GLOBAL_CONFIG).read_bytes())["retries"] == 3
        assert json.loads((root / "cron/task_cron_system/sentinel.json").read_bytes()) == {
            "time": "09:00", "status": "disabled",
        }
        assert not (root / "expand/global/kemo_graph/data/kemo_graph_status.json").exists()
        write(root, "web/frontend/dist/index.html", "broken dist")
        write(root, "web/frontend/dist/broken.js", "partial output")
        write(root, "expand/global/kemo_bridge/ui/dist/partial.js", "partial bridge")
        write(root, "web/frontend/package-lock.json", "{}")
        raise UpdateError("injected frontend build failure")

    build = Mock(side_effect=fail)
    db_backup = Mock(side_effect=AssertionError("must not reach database backups"))
    dependencies = Mock(side_effect=AssertionError("must not refresh dependencies"))
    monkeypatch.setattr(cli, "build_web_frontend", build)
    monkeypatch.setattr(cli, "backup_runtime_databases", db_backup)
    monkeypatch.setattr(cli, "refresh_dependencies", dependencies)

    assert cli.main(["--yes", "--overwrite-modified"], root=root) == 1
    build.assert_called_once()
    db_backup.assert_not_called()
    dependencies.assert_not_called()
    output = capsys.readouterr()
    assert "injected frontend build failure" in output.err
    assert "源码状态：已恢复" in output.err
    assert "[3/6] 构建 Web 前端：未完成" in output.out
    assert "数据库状态：未执行迁移" in output.err
    assert "更新完成" not in output.out
    [backup] = (root / ".backups").iterdir()
    assert (backup / "store/runtime/example.py").read_bytes() == before["store/runtime/example.py"]
    assert not (backup / "store/data").exists()
    assert {name: content for name, content in tree(root).items()
            if not (name.startswith(".backups/") or name == ".update.lock")} == before


@pytest.mark.parametrize("recovery_failed", [False, True])
def test_initialization_failure_reports_forward_only_database_and_recovery_state(
    installation, monkeypatch, capsys, recovery_failed,
):
    root, _ = installation
    old = b"# previous source\n"
    write(root, "store/runtime/example.py", old.decode())
    write(root, BASELINE, json.dumps({"store/runtime/example.py": hashlib.sha256(old).hexdigest()}))
    database = Path("runtime/logs.sqlite3")
    (root / database).parent.mkdir()
    with closing(sqlite3.connect(root / database)) as conn, conn:
        conn.execute("CREATE TABLE logs (value TEXT)")
        conn.execute("INSERT INTO logs VALUES ('original')")

    def fail_after_migration(*, root, dry_run, backups):
        assert not dry_run and backups.directory is not None
        with closing(sqlite3.connect(backups.directory / database)) as conn:
            assert conn.execute("SELECT value FROM logs").fetchall() == [("original",)]
        with closing(sqlite3.connect(root / database)) as conn, conn:
            conn.execute("INSERT INTO logs VALUES ('forward migration')")
        raise UpdateError("injected migration failure")

    fail = Mock(side_effect=fail_after_migration)
    monkeypatch.setattr(cli, "initialize_user_memory_databases", fail)
    if recovery_failed:
        monkeypatch.setattr(transaction, "restore_backup", Mock(side_effect=OSError("rollback unavailable")))

    import_path = sys.path.copy()
    assert cli.main(["--module", "core", "--yes"], root=root) == (3 if recovery_failed else 1)
    assert sys.path == import_path
    fail.assert_called_once()
    error = capsys.readouterr().err
    assert "可能已前向迁移，未自动回滚" in error
    with closing(sqlite3.connect(root / database)) as conn:
        assert conn.execute("SELECT value FROM logs ORDER BY rowid").fetchall() == [
            ("original",), ("forward migration",),
        ]
    assert (root / ".update.maintenance").exists() is recovery_failed
    if recovery_failed:
        assert "不要启动服务或再次更新" in error
        assert cli.main(["--module", "core", "--yes"], root=root) == 1
        assert "未解除的更新维护标记" in capsys.readouterr().err
    else:
        assert (root / "store/runtime/example.py").read_bytes() == old
        assert "源码状态：已恢复" in error


def test_restart_opt_in_uses_existing_helper_without_parent_pid(installation, monkeypatch, capsys):
    root, _ = installation
    read = inputs(monkeypatch, "", "2", "1457")
    run = Mock()
    monkeypatch.setattr(cli, "run", run)

    assert cli.main(["--module", "core"], root=root) == 0
    assert read.call_count == 3
    run.assert_called_once_with([cli.sys.executable, str(root / "restart.py"), "--port=1457"], cwd=root)
    assert "业务状态请在 Web 中确认" in capsys.readouterr().out
