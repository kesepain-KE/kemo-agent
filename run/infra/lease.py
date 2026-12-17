"""Single registry for process-local and file-backed runtime leases."""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any


_LEASE_GUARD = threading.Lock()
_LEASED_ROOTS: set[str] = set()


class SystemCronLease:
    """Hold one cross-process system-scheduler leadership lease per root.

    Volatile ``next_run_at`` values are safe only while a single process owns
    system-task execution.  The operating-system file lock is released even
    after an unclean process exit, while the process-local set also prevents
    two scheduler objects in the same interpreter from becoming leaders.
    """

    def __init__(self, root: Path, *, namespace: str = "system-cron") -> None:
        if re.fullmatch(r"[a-z][a-z0-9-]{0,63}", namespace) is None:
            raise ValueError("调度租约名称无效")
        self.root = root.resolve()
        self.path = self.root / "runtime" / f".{namespace}.lock"
        self._root_key = os.path.normcase(str(self.root)) + ":" + namespace
        self._handle: Any | None = None

    @property
    def owned(self) -> bool:
        return self._handle is not None

    def try_acquire(self) -> bool:
        if self._handle is not None:
            return True
        with _LEASE_GUARD:
            if self._root_key in _LEASED_ROOTS:
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+b")
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
            except (BlockingIOError, OSError):
                handle.close()
                return False
            _LEASED_ROOTS.add(self._root_key)
            self._handle = handle
            return True

    def release(self) -> None:
        with _LEASE_GUARD:
            handle = self._handle
            if handle is None:
                return
            self._handle = None
            _LEASED_ROOTS.discard(self._root_key)
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
