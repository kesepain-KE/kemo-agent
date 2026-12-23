"""Session-scoped writer serialization and live-execution fencing."""

from __future__ import annotations

from contextlib import contextmanager
import time
import weakref
import os
import threading
from pathlib import Path


_SESSION_LOCKS: weakref.WeakValueDictionary[tuple[str, str, str, str], _SessionLock] = weakref.WeakValueDictionary()
_HELD: set[_SessionLock] = set()
_WAIT_SECONDS = 30.0
_SESSION_LOCKS_GUARD = threading.Lock()


class _SessionLock:
    """Reentrant writer lock with a durable fence for response-closed children."""
    def __init__(self, root, user, source, session_id):
        self.identity = root, user, source, session_id
        self.lock = threading.RLock()
        self.depth = threading.local()

    def acquire(self, blocking=True, timeout: float = -1):
        if not self.lock.acquire(blocking, timeout):
            return False
        try:
            if not getattr(self.depth, "value", 0):
                from run.agents import ensure_session_execution_available
                ensure_session_execution_available(*self.identity)
        except BaseException as exc:
            self.lock.release()
            if not blocking and isinstance(exc, Exception):
                return False
            raise
        # Pin even if a caller acquires via session_lock(...).acquire() without
        # holding a local reference. Waiters keep their own strong reference.
        with _SESSION_LOCKS_GUARD:
            _HELD.add(self)
        self.depth.value = getattr(self.depth, "value", 0) + 1
        return True

    def release(self):
        with _SESSION_LOCKS_GUARD:
            self.lock.release()
            self.depth.value -= 1
            if not self.depth.value:
                _HELD.discard(self)

    def wait_for_writer(self, cancel_event=None):
        from run.agents import SessionExecutionBusyError
        # Uncontended requests enter the normal cancellation path, which
        # records a cancelled turn. Only a blocked waiter may exit uncommitted.
        if self.acquire(timeout=0):
            return True
        deadline = time.monotonic() + _WAIT_SECONDS
        while cancel_event is None or not cancel_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SessionExecutionBusyError("会话已有操作正在执行，等待超时，未启动新请求")
            if self.acquire(timeout=min(0.1, remaining)):
                if cancel_event is not None and cancel_event.is_set():
                    self.release()
                    return False
                return True
        return False

    @contextmanager
    def writer(self, cancel_event):
        acquired = self.wait_for_writer(cancel_event)
        try:
            yield acquired
        finally:
            if acquired:
                self.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def session_lock(
    root: Path,
    user: str,
    source: str,
    session_id: str,
) -> _SessionLock:
    # Windows paths are case-insensitive.  Normalize only the path component
    # so aliases such as ``E:\\code\\kemo-agent`` and ``e:\\code\\kemo-agent``
    # cannot bypass the same in-process session lock; user/source/session
    # values remain case-sensitive protocol identities.
    key = (os.path.normcase(str(root.resolve())), user, source, session_id)
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = _SessionLock(root, user, source, session_id)
            _SESSION_LOCKS[key] = lock
        return lock
