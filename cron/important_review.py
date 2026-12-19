"""One review per profile across web workers and the system scheduler."""
from __future__ import annotations

from hashlib import sha256
import logging
from pathlib import Path
import threading
from typing import Any, Callable

from run.infra import SystemCronLease
from run.memory import connection


class ImportantReview:
    def __init__(self, root: Path, user: str):
        self.root, self.user = root, user
        key = sha256(user.casefold().encode()).hexdigest()[:32]
        self.lease = SystemCronLease(root, namespace=f"memory-defrag-{key}")

    def _snapshot(self) -> tuple[str, str]:
        with connection(self.root, self.user) as db:
            meta = dict(db.execute(
                "SELECT key,value FROM memory_meta WHERE key IN ('important_review','important_view_revision')"
            ))
        return meta.get("important_review", "idle"), meta.get("important_view_revision", "")

    def _set(self, status: str) -> None:
        with connection(self.root, self.user, write=True) as db:
            db.execute("INSERT OR REPLACE INTO memory_meta(key,value) VALUES('important_review',?)", (status,))

    def status(self) -> str:
        status, _ = self._snapshot()
        if status == "running" and self.lease.try_acquire():
            # A stopped process releases the OS lease. Never replay a paid call.
            try:
                status, _ = self._snapshot()
                if status == "running":
                    status = "interrupted"
                    self._set(status)
            finally:
                self.lease.release()
        return status

    def run(self, work: Callable[[], dict[str, Any]], *, background: bool = False) -> dict[str, Any]:
        if not self.lease.try_acquire():
            return {"status": "skipped", "reason": "important_review_busy", "data_changed": False}
        try:
            _, previous = self._snapshot()
            self._set("running")
        except BaseException:
            self.lease.release()
            raise

        def execute() -> dict[str, Any]:
            status = "failed"
            pending = None
            try:
                result = work()
                if result.get("status") == "cancelled":
                    status = "interrupted"
                elif result.get("status") == "unchanged":
                    status = "completed"
                elif (result.get("status") == "completed" and isinstance(result.get("memory_update"), dict)
                      and result["memory_update"].get("export") == "published"
                      and self._snapshot()[1] != previous):
                    status = "completed"
                elif (isinstance(result.get("memory_update"), dict)
                      and result["memory_update"].get("export") in ("pending", "blocked")):
                    result = {**result, "status": "failed", "reason": "portrait_export_" + result["memory_update"]["export"]}
                else:
                    raise RuntimeError("未确认临时重要记忆及其来源已发布")
                return result
            except Exception as exc:
                pending = getattr(exc, "completion_future", None)
                if not background:
                    raise
                logging.getLogger(__name__).warning("临时重要记忆更新失败：%s", type(exc).__name__)
                return {"status": status}
            finally:
                def finish():
                    try:
                        self._set(status)
                    finally:
                        self.lease.release()

                # A timeout does not prove that the worker has exited.
                if pending is not None and not pending.done():
                    pending.add_done_callback(lambda _: finish())
                else:
                    finish()

        if not background:
            return execute()
        try:
            threading.Thread(target=execute, name="important-review", daemon=True).start()
        except BaseException:
            try:
                self._set("failed")
            finally:
                self.lease.release()
            raise
        return {"status": "running"}
