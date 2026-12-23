"""Native process-handle inspection must not crash or bypass updater guards."""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from update import runtime_safety
from update import runtime_file_probe
from update._utils import UpdateError


@pytest.mark.parametrize("returncode,output", [
    (-1073741819, ""),
    (0, "invalid json"),
    (0, '{"writer_pid":99999}'),
    (0, '{}'),
])
def test_probe_crash_or_invalid_receipt_refuses_update(tmp_path, monkeypatch, returncode, output):
    runner = Mock(return_value=subprocess.CompletedProcess([], returncode, output))
    monkeypatch.setattr(subprocess, "run", runner)
    with pytest.raises(UpdateError, match="无法核实"):
        runtime_safety._find_database_writer([(123, 1.0)], tmp_path)
    kwargs = runner.call_args.kwargs
    assert kwargs["timeout"] <= 15
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert json.loads(kwargs["input"])["processes"] == [[123, 1.0]]


def test_probe_timeout_refuses_update(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired([], 15)))
    with pytest.raises(UpdateError, match="无法核实"):
        runtime_safety._find_database_writer([(123, 1.0)], tmp_path)


@pytest.mark.parametrize("writer", [None, 123])
def test_verified_probe_receipt_is_used(tmp_path, monkeypatch, writer):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess(
        [], 0, json.dumps({"writer_pid": writer}),
    )))
    assert runtime_safety._find_database_writer([(123, 1.0)], tmp_path) == writer


def test_probe_checks_database_path_and_process_identity(tmp_path, monkeypatch):
    process = SimpleNamespace(
        create_time=lambda: 1.0, is_running=lambda: True,
        open_files=lambda: [SimpleNamespace(path=str(tmp_path / "users/alice/history.db-wal"))],
    )
    monkeypatch.setattr(runtime_file_probe.psutil, "Process", Mock(return_value=process))
    assert runtime_file_probe.find_writer({"root": str(tmp_path), "processes": [[123, 1.0]]}) == 123
    with pytest.raises(ValueError, match="identity"):
        runtime_file_probe.find_writer({"root": str(tmp_path), "processes": [[123, 2.0]]})
    assert runtime_file_probe.find_writer({
        "root": str(tmp_path / "other"), "processes": [[123, 1.0]],
    }) is None


def test_windows_probe_inventory_stays_in_installation_and_fails_on_depth_limit(tmp_path):
    for folder in (".git", "node_modules", "users/alice/history"):
        directory = tmp_path / folder
        directory.mkdir(parents=True)
        (directory / "history.db").touch()
        (directory / "notes.txt").touch()
    assert list(runtime_file_probe._installation_databases(tmp_path)) == [
        str(tmp_path / "users/alice/history/history.db")
    ]
    with pytest.raises(ValueError, match="incomplete"):
        list(runtime_file_probe._installation_databases(tmp_path, depth=32))


def test_windows_inventory_distinguishes_user_from_dependencies(tmp_path):
    user = tmp_path / "users/node_modules"
    for folder in (user / "history", user / "project/node_modules", tmp_path / "web/node_modules"):
        folder.mkdir(parents=True)
        (folder / "cards.sqlite3").touch()
    assert not list(runtime_file_probe._installation_databases(tmp_path))
    (user / "user_config.yaml").write_text("{}")
    assert list(runtime_file_probe._installation_databases(tmp_path)) == [str(user / "history/cards.sqlite3")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing modes")
@pytest.mark.parametrize("name", ["alice", "node_modules"])
def test_windows_busy_transaction_refuses_even_legacy_parent(tmp_path, name):
    from run.config import validate_user_name
    from update.migrations import runtime_database_paths

    user = tmp_path / "users" / validate_user_name(name)
    database = user / "history/cards.sqlite3"
    database.parent.mkdir(parents=True)
    (user / "user_config.yaml").write_text("{}")
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE example (id INTEGER)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO example VALUES (1)")
        assert database in runtime_database_paths(tmp_path)
        with pytest.raises(UpdateError, match="正被占用"):
            runtime_safety._find_database_writer([], tmp_path)
        # Older updaters only check exit status and writer_pid after replacing the probe.
        result = subprocess.run(
            [sys.executable, runtime_file_probe.__file__],
            input=json.dumps({"root": str(tmp_path), "processes": []}),
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 3
        assert json.loads(result.stdout) == {"writer_pid": None, "database_busy": True}
    assert runtime_safety._find_database_writer([], tmp_path) is None


@pytest.mark.parametrize("code,receipt", [
    (0, {"writer_pid": None}), (0, {"writer_pid": 123}),
    (0, {"writer_pid": None, "database_busy": True}),
    (3, {"writer_pid": None, "database_busy": False}),
    (2, {"writer_pid": None, "database_busy": False}),
])
def test_windows_requires_consistent_receipt(tmp_path, monkeypatch, code, receipt):
    monkeypatch.setattr(sys, "platform", "win32")
    result = subprocess.CompletedProcess([], code, json.dumps(receipt))
    monkeypatch.setattr(subprocess, "run", Mock(return_value=result))
    with pytest.raises(UpdateError, match="无法核实"):
        runtime_safety._find_database_writer([(123, 1.0)], tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing modes")
@pytest.mark.parametrize("name", ["memory.sqlite3", "cards.db-WAL", "logs.sqlite-shm", "x.db-journal"])
def test_real_windows_probe_checks_occupied_files_even_without_candidate_pids(tmp_path, name):
    database = tmp_path / name
    database.write_bytes(b"untouched")
    with database.open("rb"):
        with pytest.raises(UpdateError, match="正被占用"):
            runtime_safety._find_database_writer([], tmp_path)
    assert runtime_safety._find_database_writer([], tmp_path) is None
    assert database.read_bytes() == b"untouched"
    (tmp_path / "other").mkdir()
    with database.open("rb"):
        assert runtime_safety._find_database_writer([], tmp_path / "other") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing modes")
def test_windows_probe_rejects_identity_change_and_access_error(tmp_path, monkeypatch):
    payload = {"root": str(tmp_path), "processes": [[123, 2.0]]}
    monkeypatch.setattr(runtime_file_probe.psutil, "Process", Mock(return_value=SimpleNamespace(create_time=lambda: 1.0)))
    with pytest.raises(ValueError, match="identity"):
        runtime_file_probe._windows_database_busy(payload)
    import _winapi

    (tmp_path / "memory.db").touch()
    monkeypatch.setattr(_winapi, "CreateFile", Mock(side_effect=PermissionError("denied")))
    with pytest.raises(PermissionError):
        runtime_file_probe._windows_database_busy({**payload, "processes": []})


@pytest.mark.parametrize("receipt", [
    {"writer_pid": None, "database_busy": 0}, {"writer_pid": 123, "database_busy": False},
])
def test_database_probe_rejects_ambiguous_receipt(tmp_path, monkeypatch, receipt):
    result = subprocess.CompletedProcess([], 0, json.dumps(receipt))
    monkeypatch.setattr(subprocess, "run", Mock(return_value=result))
    with pytest.raises(UpdateError, match="无法核实"):
        runtime_safety._find_database_writer([(123, 1.0)], tmp_path)
