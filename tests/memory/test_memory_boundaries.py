"""Object identity and time/lease seams shared by the SQLite mixins."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from run import memory
from run.memory.sqlite import SqliteMemoryStore


def test_memory_store_contract_and_single_lock(tmp_path, monkeypatch):
    assert memory.MemoryStore is SqliteMemoryStore
    first = memory.MemoryStore(tmp_path, "alice", {})
    second = memory.MemoryStore(tmp_path / ".", "alice", {})
    assert first._lock is second._lock is memory._store_lock(tmp_path, "alice")
    assert first._lock is not memory.MemoryStore(tmp_path, "bob", {})._lock
    assert memory.tier_rules({})["seven_days"] == memory.TierRule("seven_days", 7, 3, "one_month")
    fixed = datetime(2026, 12, 14, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(memory, "utc_now", lambda: fixed)
    assert memory.local_day() == "2026-12-15"
    assert memory.parse_time(memory.iso(fixed)) == fixed


def test_sqlite_uses_typed_rules_and_validators():
    from run.memory import clock, rules, validation

    for symbol in ("MemoryError", "MemoryIntegrityError", "MemoryConfigError", "TierRule", "MemoryLocation",
                   "TierPromptSelection", "memory_domain_rules", "tier_rules", "memory_extraction_candidate_limit"):
        assert getattr(memory, symbol) is getattr(rules, symbol)
    assert memory.normalize_memory_filename is validation.normalize_memory_filename
    assert memory.iso is clock.iso
    with pytest.raises(memory.MemoryConfigError):
        rules.memory_domain_rules({"memory": {"domain_rules": {"state": {"refresh_expiry_on_update": 1}}}})
    assert validation.validate_memory_fragment_size("字" * 4000, "A")[1] == "A"
    with pytest.raises(memory.MemoryError):
        validation.validate_memory_fragment_size("字" * 4001, "B")
    for file in Path(memory.__file__).parent.glob("sqlite*.py"):
        assert "memory_api" not in file.read_text("utf-8")


def test_manual_and_scheduled_leases_have_one_owner(tmp_path):
    from run.infra import SystemCronLease
    from run.memory import defrag
    from run.scheduler import SystemCronLease as ScheduledLease

    assert defrag.SystemCronLease is ScheduledLease is SystemCronLease
    a = SystemCronLease(tmp_path, namespace="memory-defrag-test")
    b = ScheduledLease(tmp_path, namespace="memory-defrag-test")
    assert a.path == tmp_path / "runtime" / ".memory-defrag-test.lock"
    assert a.try_acquire()
    try:
        assert not b.try_acquire()
    finally:
        a.release()
    assert b.try_acquire()
    b.release()
