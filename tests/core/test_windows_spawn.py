"""Exercise the actual Windows venv redirector, not just the launch flags."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from run.infra import detached_subprocess_kwargs, hidden_subprocess_kwargs


_PROBE = """
import ctypes
import os
from pathlib import Path
import sys
sys.path.extend(sys.argv[1:])
from run.infra.process_execution import start_isolated_tool

def probe(context):
    event = context['cancel_event']
    return os.getpid(), ctypes.windll.kernel32.GetConsoleWindow(), event.wait(10)

if __name__ == '__main__':
    for foreground in (True, False):
        call = start_isolated_tool(
            module_path=Path(__file__), function_name='probe',
            arguments={}, context={}, own_shell_group=foreground,
        )
        try:
            call.request_cancel()
            reply = call.receive(15)
            assert reply == {'ok': True, 'value': (call.process.pid, 0, True)}, reply
            assert call.wait(5)
        finally:
            if call.is_alive():
                call.terminate()
            call.close()
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows venv redirector")
def test_hidden_venv_uses_real_worker_pid_and_shared_events(tmp_path):
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(tmp_path)],
        check=True, timeout=60, **hidden_subprocess_kwargs(),
    )
    probe = tmp_path / "worker.py"
    probe.write_text(_PROBE, encoding="utf-8")
    python = tmp_path / "Scripts" / "python.exe"
    subprocess.run(
        [str(python), "-B", str(probe), str(Path(__file__).resolve().parents[2]), *sys.path],
        stdin=subprocess.DEVNULL, check=True, timeout=55, **detached_subprocess_kwargs(),
    )
