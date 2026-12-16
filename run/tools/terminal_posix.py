"""A real controlling terminal in its own session, not merely redirected pipes."""
from __future__ import annotations

import errno
import fcntl
import os
import struct
import subprocess
import termios
import sys


def _claim_terminal():
    # Popen has already created the session and attached stdin to the slave.
    if sys.platform != "win32":
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _resize(fd, cols, rows):
    if sys.platform != "win32":
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _open_pty() -> tuple[int, int]:
    if sys.platform == "win32":
        raise OSError("Windows 需要 ConPTY")
    return os.openpty()


class PosixTerminal:
    stderr = None

    def __init__(self, command, cwd, env, cols, rows):
        master, slave = _open_pty()
        self.stdout = self
        self.master = master
        try:
            _resize(slave, cols, rows)
            self.stdin = os.fdopen(os.dup(master), "wb", buffering=0)
            try:
                # Only the detached, single-threaded worker calls this constructor.
                self.child = subprocess.Popen(
                    command, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                    start_new_session=True, preexec_fn=_claim_terminal,
                )
            except BaseException:
                self.stdin.close()
                raise
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.pid = self.child.pid
        self.wait = self.child.wait
        self.poll = self.child.poll
        self.kill = self.child.kill
        self.terminate = self.child.terminate

    @property
    def returncode(self):
        return self.child.returncode

    def read(self, size):
        try:
            return os.read(self.master, size)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux reports EIO on final slave close.
                raise
            return b""

    def resize(self, cols, rows):
        _resize(self.master, cols, rows)

    def finish_output(self):
        self.stdin.close()

    def close(self):
        self.stdin.close()
        if self.master >= 0:
            os.close(self.master)
            self.master = -1
