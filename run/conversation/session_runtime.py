"""Conversation entry for the shared session writer and ledger fence."""
from __future__ import annotations

from pathlib import Path

from run.infra import session_writer, session_writer_lock

_SessionLock = session_writer.SessionWriterLock
_SESSION_LOCKS = session_writer._SESSION_LOCKS
_SESSION_LOCKS_GUARD = session_writer._SESSION_LOCKS_GUARD
_HELD = session_writer._HELD
_WAIT_SECONDS = session_writer.DEFAULT_WAIT_SECONDS


def _wait_seconds() -> float:
    return _WAIT_SECONDS


def session_lock(
    root: Path,
    user: str,
    source: str,
    session_id: str,
) -> _SessionLock:
    from run.agents import SessionExecutionBusyError, ensure_session_execution_available

    return session_writer_lock(
        root, user, source, session_id,
        check_available=ensure_session_execution_available,
        busy_error=SessionExecutionBusyError,
        wait_seconds=_wait_seconds,
    )
