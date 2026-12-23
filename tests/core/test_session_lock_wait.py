import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest

from run.agents import SessionExecutionBusyError
from run.conversation import session_runtime as locks


def test_writer_wait_cancels_and_times_out_without_bypassing_fence(tmp_path, monkeypatch):
    monkeypatch.setattr(locks, "_WAIT_SECONDS", 0.3)
    def writer():
        return locks.session_lock(tmp_path, "alice", "web", "same")

    with ThreadPoolExecutor(max_workers=1) as pool, writer() as lock:
        with lock.writer(None) as acquired:
            assert acquired and lock is writer()
        cancel = threading.Event()
        waiting = pool.submit(writer().wait_for_writer, cancel)
        cancel.set()
        assert waiting.result(timeout=2) is False
        with pytest.raises(SessionExecutionBusyError):
            pool.submit(writer().wait_for_writer).result(timeout=2)
    assert writer() is lock
    reference = weakref.ref(lock)
    del lock, waiting
    gc.collect()
    assert reference() is None
