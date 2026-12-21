"""Public Web entry point and platform-specific restart launcher."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from run.infra import detached_subprocess_kwargs
from web.app_factory import create_app
from web.schemas import (
    ChatBody,
    DeleteManyBody,
    GuidanceBody,
    LoginBody,
    MemoryWriteBody,
    PreferencesBody,
    RestartBody,
    RunCancelBody,
    SessionClientBody,
    SessionRenameBody,
    SessionWithdrawIntegrationBody,
    SkillToggleBody,
    SoulBody,
    TextBody,
    TokenLoginBody,
)


__all__ = [
    "ChatBody",
    "DeleteManyBody",
    "GuidanceBody",
    "LoginBody",
    "MemoryWriteBody",
    "PreferencesBody",
    "RestartBody",
    "RunCancelBody",
    "SessionClientBody",
    "SessionRenameBody",
    "SessionWithdrawIntegrationBody",
    "SkillToggleBody",
    "SoulBody",
    "TextBody",
    "TokenLoginBody",
    "create_app",
]


def _spawn_restart_helper(base: Path, port: int) -> int:
    command = [
        sys.executable,
        str(base / "restart.py"),
        f"--port={port}",
        f"--parent-pid={os.getpid()}",
    ]
    process = subprocess.Popen(
        command, cwd=str(base), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        **detached_subprocess_kwargs(),
    )
    return process.pid
