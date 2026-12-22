"""Fail closed on a database-only rollback across an owner's control action."""
from __future__ import annotations

from contextlib import contextmanager
import os
import time
import uuid


@contextmanager
def publication(path):
    """Serialize only anchor publication and snapshot acquisition, never the read workload."""
    from run.infra import SystemCronLease
    lease = SystemCronLease(path.parent.parent, namespace="memory-control")
    deadline = time.monotonic() + 5
    while not lease.try_acquire():
        if time.monotonic() >= deadline:
            raise TimeoutError("记忆控制水位正在发布，未取得一致快照")
        time.sleep(0.01)
    try:
        yield
    finally:
        lease.release()


def require_absent_marker(path):
    from run.memory.rules import MemoryIntegrityError
    marker = path.with_name("memory.control")
    if marker.exists() or marker.is_symlink():
        raise MemoryIntegrityError("control_mismatch", "记忆数据库缺失，已保留独立控制水位，禁止自动建库")


def check_anchor(db, path):
    from run.memory.rules import MemoryIntegrityError
    marker = path.with_name("memory.control")
    if marker.is_symlink():
        raise MemoryIntegrityError("control_path", "记忆控制水位路径无效")
    existing = marker.read_text("ascii") if marker.exists() else ""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_meta'").fetchone():
        expected = ""
    else:
        row = db.execute("SELECT value FROM memory_meta WHERE key='control_anchor'").fetchone()
        expected = row[0] if row else ""
    if existing != expected or (not existing and marker.exists()):
        raise MemoryIntegrityError("control_mismatch", "记忆库与独立控制水位不一致，已停止读写。请恢复最新一致备份，不要删除控制文件。")


def epoch(db):
    row = db.execute("SELECT value FROM memory_meta WHERE key='control_epoch'").fetchone()
    return row[0] if row else None


def advance(db, path):
    # If the database commit fails after publication, block the old database
    # instead of silently resurrecting revoked content.
    db.execute("""DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_watermark',
                  'portrait_review_ids','classification_pending','classification_last')""")
    marker = path.with_name("memory.control")
    version = uuid.uuid4().hex
    db.execute("INSERT OR REPLACE INTO memory_meta VALUES('control_anchor',?)", (version,))
    pending = marker.with_name("memory.control." + version + ".new")
    with pending.open("x", encoding="ascii") as stream:
        stream.write(version)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, marker)
