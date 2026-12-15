import asyncio
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import sqlite3
import subprocess
import sys

import httpx
import pytest

from cron.system_tasks import execute_memory_defrag
from run.memory import DEFAULT_TIERS, MemoryStore, read_memory_sources, utc_now
from run.memory.defrag import DefragBusyError, latest_duplicate_report, merge_duplicate, scan_duplicates
from run.memory.generated_skills import reconcile, record_sources
from run.memory.replacements import preview_replacement
from run.memory.store import connection
from run.memory.work import WorkLedger
from run.scheduler.runtime_state import SystemCronLease
from tests.type_assertions import require_present
from tests.memory.test_fragment_replacements import root, seed
from web.app import create_app
from web.service import WebRunService


BODY = "项目甲使用本地构建。然后运行回归测试。"
KEEP = "seven_days:保留.md"
DUP = "seven_days:重复.md"
USER = "alice"


@pytest.fixture
def duplicates(root, monkeypatch):
    now = utc_now()
    left = seed(root, monkeypatch, KEEP, BODY, "先跑本地构建。", now)
    right = seed(root, monkeypatch, DUP, BODY, "本地构建后跑回归。", now - timedelta(days=1))
    return left, right


def test_duplicate_merge_snapshots_and_transfers_sources_before_retrying_export(root, duplicates, monkeypatch):
    store = MemoryStore(root, USER, {})
    keep_before = store.get_entry("seven_days", "保留.md")
    dup_before = store.get_entry("seven_days", "重复.md")
    record_sources(root, USER, "fixture-skill", [DUP])
    assert reconcile(root, USER)["fixture-skill"]["status"] == "active"
    assert scan_duplicates(root, USER)["pairs"] == [{"keep_ref": KEEP, "duplicate_ref": DUP}]
    assert store.get_entry("seven_days", "重复.md") == dup_before
    preview = preview_replacement(root, USER, KEEP, DUP)
    assert preview["can_merge"] and not preview["can_confirm"]

    with monkeypatch.context() as failure:
        def unavailable(*_):
            raise OSError("disk unavailable")

        failure.setattr("run.memory.defrag.publish_duplicate", unavailable)
        merged = merge_duplicate(root, USER, KEEP, DUP, snapshot=preview["snapshot"])
    assert merged["archive_export"] == "pending"
    assert latest_duplicate_report(root, USER)["archive_pending"] == 1
    assert store.get_entry("seven_days", "重复.md") is None
    assert store.get_entry("seven_days", "保留.md") == keep_before
    sources = read_memory_sources(root, USER, memory_ref=KEEP)
    assert {card["card_id"] for archive in sources["archives"] for card in archive["cards"]} == set(duplicates)
    skill = reconcile(root, USER)["fixture-skill"]
    assert skill["status"] == "stale" and skill["sources"][0]["filename"] == "重复.md"

    assert scan_duplicates(root, USER)["archive_pending"] == 0
    assert merge_duplicate(root, USER, KEEP, DUP, snapshot=preview["snapshot"])["archive_export"] == "published"
    directory = root / "users" / USER / "improve" / "expired_memory" / "duplicates"
    archive, = directory.glob("*/*.md")
    assert archive.read_text("utf-8").endswith(BODY + "\n")
    job = WorkLedger(root, USER).require(merged["archive_id"])
    assert job["status"] == "completed" and job["attempts"] == 2

    # Reconstruct just the original rows in this disposable database.
    payload = job["payload"]
    with connection(root, USER, write=True) as db:
        for table, rows in (
            ("memory_fragments", [payload["fragment"]]),
            ("memory_source_state", [{"fragment_id": payload["fragment"]["id"]}] if payload["had_sources"] else []),
            *((table, payload[table]) for table in ("memory_weight_events", "memory_source_archives", "memory_source_cards")),
        ):
            for row in rows:
                db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                           tuple(row.values()))
    assert store.get_entry("seven_days", "重复.md") == dup_before
    restored = read_memory_sources(root, USER, memory_ref=DUP)
    assert restored["archives"][0]["cards"][0]["card_id"] == duplicates[1]


def test_failed_merge_transaction_does_not_lose_fragment_or_provenance(root, duplicates):
    preview = preview_replacement(root, USER, KEEP, DUP)
    with connection(root, USER, write=True) as db:
        db.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON memory_fragments "
                   "BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END")
    with pytest.raises(sqlite3.IntegrityError, match="fixture rollback"):
        merge_duplicate(root, USER, KEEP, DUP, snapshot=preview["snapshot"])
    assert not WorkLedger(root, USER).pending("archive")
    for ref, card in zip((KEEP, DUP), duplicates):
        sources = read_memory_sources(root, USER, memory_ref=ref)
        archive, = sources["archives"]
        assert archive["cards"][0]["card_id"] == card


def test_stale_merge_is_rejected_after_promotion(root, duplicates):
    store = MemoryStore(root, USER, {})
    preview = preview_replacement(root, USER, KEEP, DUP)
    store._promote_location(require_present(store.locate("重复.md")), "one_month", utc_now())
    with pytest.raises(ValueError, match="重新预览"):
        merge_duplicate(root, USER, KEEP, DUP, snapshot=preview["snapshot"])
    assert require_present(store.get_entry("one_month", "重复.md"))["content"] == BODY
    assert require_present(store.get_entry("seven_days", "保留.md"))["content"] == BODY
    assert not WorkLedger(root, USER).pending("archive")


def test_duplicate_scan_excludes_other_domains_tiers_and_expired_rows(root, duplicates):
    store = MemoryStore(root, USER, {})
    for tier, name, domain in (
        ("seven_days", "状态甲", "state"), ("seven_days", "状态乙", "state"),
        ("one_month", "月", "fact"), ("seven_days", "关系", "relation"),
        ("permanent", "永久甲", "fact"), ("permanent", "永久乙", "fact"),
    ):
        store.create_fragment(tier, name, BODY, domain=domain)
    store.create_fragment("seven_days", "已到期", BODY, now=utc_now() - timedelta(days=8))
    assert scan_duplicates(root, USER)["pairs"] == [{"keep_ref": KEEP, "duplicate_ref": DUP}]
    assert not preview_replacement(root, USER, "permanent:永久甲.md", "permanent:永久乙.md")["can_merge"]


def test_no_expiration_uses_existing_temporary_tier_and_remains_eligible(root, duplicates):
    tiers = deepcopy(DEFAULT_TIERS)
    tiers["seven_days"]["days"] = None
    store = MemoryStore(root, USER, {"memory": {"tiers": tiers}})
    new = store.create_fragment("seven_days", "无期限", BODY)
    assert new["expires_at"] is None and new["tier"] == "seven_days"
    store.set_important_view_sources(["无期限"])
    assert store.important_view_status()["is_current"] and not store.integrity_issues()
    assert scan_duplicates(root, USER)["pairs"] == [
        {"keep_ref": "seven_days:无期限.md", "duplicate_ref": KEEP},
        {"keep_ref": "seven_days:无期限.md", "duplicate_ref": DUP},
    ]


def test_two_processes_share_manual_and_scheduled_defrag_lease(root, duplicates):
    key = sha256(USER.encode()).hexdigest()[:32]
    lease = SystemCronLease(root, namespace=f"memory-defrag-{key}")
    assert lease.try_acquire()
    try:
        code = (
            "from pathlib import Path; import sys;"
            "from cron.system_tasks import execute_memory_defrag;"
            "r=execute_memory_defrag(Path(sys.argv[1]), 'alice', cancel_event=None);"
            "assert r['status']=='skipped' and r['reason']=='memory_defrag_busy', r"
        )
        subprocess.run([sys.executable, "-c", code, str(root)], check=True, timeout=15)
        with pytest.raises(DefragBusyError):
            scan_duplicates(root, USER)
    finally:
        lease.release()
    assert execute_memory_defrag(root, USER, cancel_event=None)["requested"] == 1


def test_merge_requires_boolean_confirmation_over_http(root, duplicates):
    async def check():
        path = "/api/users/alice/memory"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service=WebRunService(root))),
                                     base_url="http://localhost") as client:
            report = await client.post(path + "/duplicates/scan")
            assert report.status_code == 200
            assert report.json()["pairs"] == [{"keep_ref": KEEP, "duplicate_ref": DUP}]
            preview = await client.get(path + "/replacements/preview", params={"older_ref": KEEP, "newer_ref": DUP})
            assert preview.status_code == 200
            fields = {"older_ref": KEEP, "newer_ref": DUP, "snapshot": preview.json()["snapshot"]}
            for value in (False, 1, "true"):
                assert (await client.post(path + "/duplicates/merge", json={**fields, "confirmed": value})).status_code == 400
            assert MemoryStore(root, USER, {}).get_entry("seven_days", "重复.md") is not None
            result = await client.post(path + "/duplicates/merge", json={**fields, "confirmed": True})
            assert result.status_code == 200 and result.json()["archive_export"] == "published"

    asyncio.run(check())
