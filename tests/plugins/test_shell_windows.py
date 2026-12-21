from pathlib import Path

import pytest

from plugins.shell import tool, windows_shell


@pytest.mark.parametrize("kind", ["wsl", "git_bash"])
def test_explicit_bash_backend_with_both_installed(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(tool, "_is_windows", lambda: True)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("BASH_ENV", "must-not-run")
    for name in ("System32/wsl.exe", "Git/cmd/git.exe", "Git/bin/bash.exe"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    command = """printf '%s' "$HOME" """
    argv, implicit, resolved, env = tool._prepare_process_command(
        command, kind, env_extra={"PATH": str(tmp_path / "Git/cmd")}, cwd=tmp_path,
    )
    launch = (
        [str(tmp_path / "System32/wsl.exe"), "--exec", "bash"] if kind == "wsl"
        else [str((tmp_path / "Git/bin/bash.exe").resolve())]
    )
    assert argv == [*launch, "--noprofile", "--norc", "-c", command]
    assert not implicit and resolved == kind
    assert "BASH_ENV" not in env
    if kind == "wsl":
        assert env["WSL_UTF8"] == "1"


@pytest.mark.parametrize("kind, binary", [("git_bash", "git/bin/bash.exe"), ("pwsh", "pwsh/pwsh.exe")])
def test_portable_windows_interpreter_without_path(tmp_path, monkeypatch, kind, binary):
    monkeypatch.setattr(tool, "_is_windows", lambda: True)
    monkeypatch.setattr(windows_shell, "_RUNTIMES", tmp_path / "runtime")
    (tmp_path / Path(binary).name).touch()
    assert tool._find_shell_executable(kind, search_path="", cwd=tmp_path) is None
    path = tmp_path / "runtime" / binary
    path.parent.mkdir(parents=True)
    path.touch()
    assert tool._find_shell_executable(kind, search_path="", cwd=tmp_path) == str(path.resolve())


@pytest.mark.parametrize("kind", ["bash", "bash_login", "wsl"])
def test_mount_mapped_before_host_validation(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(tool, "_is_windows", lambda: True)
    seen = []

    def inspect(value, root):
        seen.append(value)
        return root

    monkeypatch.setattr(tool, "_resolve_cwd", inspect)
    monkeypatch.setattr(tool, "_execute", lambda *a, **kw: {"ok": True, "output": "ok"})
    tool.run("pwd", working_dir="/mnt/d/kemo agent", shell_type=kind,
             context={"root": str(tmp_path), "tool_timeout": 10})
    assert seen == ["D:/kemo agent"]
    assert windows_shell.bash_working_dir("/mnt/e") == "E:/"
    assert windows_shell.bash_working_dir("/mnt/data") == "/mnt/data"
