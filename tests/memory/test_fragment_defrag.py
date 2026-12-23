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
from run.memory.defrag import DefragBusyError, memory_writer_lease, merge_exact
from run.memory.generated_skills import reconcile, record_sources
from run.memory.replacements import pair_snapshot
from run.memory.store import connection
from run.memory.work import WorkLedger
from run.scheduler.runtime_state import SystemCronLease
from tests.type_assertions import require_present
from tests.cards import test_runtime
from tests.memory.test_fragment_replacements import seed
from web.app import create_app
from web.service import WebRunService


root = test_runtime.root
BODY = "项目甲使用本地构建。然后运行回归测试。"
KEEP = "seven_days:保留.md"
DUP = "seven_days:重复.md"
USER = "alice"


def schedule(root, mode="exact"):
    return execute_memory_defrag(root, USER, config={"memory": {"fragment_maintenance": mode}}, cancel_event=None)


@pytest.fixture
def duplicates(root, monkeypatch):
    now = utc_now()
    left = seed(root, monkeypatch, KEEP, BODY, "先跑本地构建。", now - timedelta(days=1))
    right = seed(root, monkeypatch, DUP, BODY, "本地构建后跑回归。", now)
    return left, right


@pytest.mark.parametrize("incoming,existing", [(False, False), (True, False), (False, True)])
def test_exact_merge_preserves_legacy_auto_supersedes(root, duplicates, incoming, existing):
    from run.memory.catalog import connect

    store = MemoryStore(root, USER, {})
    store.create_fragment("seven_days", "相邻.md", "相邻记录", domain="fact")
    with connection(root, USER, write=True) as db:
        keep, duplicate, neighbor = (row[0] for row in db.execute("SELECT id FROM memory_fragments ORDER BY id"))
        before = (neighbor, duplicate, "supersedes") if incoming else (duplicate, neighbor, "supersedes")
        after = (neighbor, keep, "supersedes") if incoming else (keep, neighbor, "supersedes")
        for automatic in (True, False):
            with pytest.raises(ValueError):
                connect(db, *before, automatic=automatic)
        for edge in ([before, after] if existing else [before]):
            db.execute("INSERT INTO memory_links VALUES(?,?,?)", edge)
            db.execute("INSERT INTO memory_auto_links VALUES(?,?,?)", edge)
        rev = db.execute("SELECT revision FROM memory_fragments WHERE id=?", (neighbor,)).fetchone()[0]

    result = merge_exact(store, utc_now(), lambda: False)
    assert result == {"requested": 1, "merged": 1, "deferred": 0, "more": False}
    with connection(root, USER) as db:
        for table in ("memory_links", "memory_auto_links"):
            assert [tuple(row) for row in db.execute(f"SELECT * FROM {table}")] == [after]
        assert not db.execute("SELECT * FROM memory_fact_replacements").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT revision FROM memory_fragments WHERE id=?", (neighbor,)).fetchone()[0] == rev + 1
    archived, = WorkLedger(root, USER).pending("archive")
    original, = archived["payload"]["memory_links"]
    assert (original["origin"], original["target"], original["kind"]) == before
    assert archived["payload"]["memory_auto_links"] == [original]
    assert {c["card_id"] for a in read_memory_sources(root, USER, memory_ref=KEEP)["archives"]
            for c in a["cards"]} == set(duplicates)


@pytest.mark.parametrize("kind,automatic", [("supersedes", False), ("unknown", True)])
def test_exact_merge_protects_manual_and_unknown_links(root, duplicates, kind, automatic):
    store = MemoryStore(root, USER, {})
    store.create_fragment("seven_days", "相邻.md", "相邻记录", domain="fact")
    with connection(root, USER, write=True) as db:
        _, duplicate, neighbor = (row[0] for row in db.execute("SELECT id FROM memory_fragments ORDER BY id"))
        edge = (duplicate, neighbor, kind)
        db.execute("INSERT INTO memory_links VALUES(?,?,?)", edge)
        if automatic:
            db.execute("INSERT INTO memory_auto_links VALUES(?,?,?)", edge)
    result = merge_exact(store, utc_now(), lambda: False)
    assert result["merged"] == 0 and result["requested"] == result["deferred"] == int(automatic)
    with connection(root, USER) as db:
        assert db.execute("SELECT COUNT(*) FROM memory_fragments").fetchone()[0] == 3
        assert [tuple(row) for row in db.execute("SELECT * FROM memory_links")] == [edge]
        assert [tuple(row) for row in db.execute("SELECT * FROM memory_auto_links")] == ([edge] if automatic else [])
    assert not WorkLedger(root, USER).pending("archive")


def test_duplicate_merge_snapshots_and_transfers_sources_before_retrying_export(root, duplicates, monkeypatch):
    store = MemoryStore(root, USER, {})
    keep_before = store.get_entry("seven_days", "保留.md")
    dup_before = store.get_entry("seven_days", "重复.md")
    record_sources(root, USER, "fixture-skill", [DUP])
    assert reconcile(root, USER)["fixture-skill"]["status"] == "active"
    stats = schedule(root, "preview")
    assert stats["requested"] == 1 and not stats["data_changed"] and "pairs" not in stats
    assert store.get_entry("seven_days", "重复.md") == dup_before

    with monkeypatch.context() as failure:
        def unavailable(*_):
            raise OSError("disk unavailable")

        failure.setattr("run.memory.defrag.publish_duplicate", unavailable)
        merged = schedule(root)
    assert (merged["merged"], merged["archive_pending"], merged["status"]) == (1, 1, "partial")
    pending, = WorkLedger(root, USER).pending("archive")
    assert pending["payload"]["keep_ref"] == KEEP and pending["payload"]["duplicate_ref"] == DUP
    assert store.get_entry("seven_days", "重复.md") is None
    assert store.get_entry("seven_days", "保留.md") == keep_before
    sources = read_memory_sources(root, USER, memory_ref=KEEP)
    assert {card["card_id"] for archive in sources["archives"] for card in archive["cards"]} == set(duplicates)
    skill = reconcile(root, USER)["fixture-skill"]
    assert skill["status"] == "active" and skill["sources"][0]["filename"] == "保留.md"

    assert schedule(root, "preview")["archive_pending"] == 0
    assert schedule(root)["merged"] == 0
    directory = root / "users" / USER / "improve" / "expired_memory" / "duplicates"
    archive, = directory.glob("*/*.md")
    assert archive.read_text("utf-8").endswith(BODY + "\n")
    job = WorkLedger(root, USER).require(pending["work_key"])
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


@pytest.mark.parametrize("both", [False, True])
def test_merge_preserves_portrait_and_future_invalidation(root, duplicates, both):
    from run.memory.portrait import freeze, render_segments
    from plugins.memory_manage.important_view import apply_important_memory_view
    store = MemoryStore(root, USER, {})
    rows, manifest = freeze(store)
    keep, duplicate = rows
    ids = [keep["id"], duplicate["id"]] if both else [duplicate["id"]]
    text, segments, featured = render_segments([{"text": BODY, "sources": ids}], rows)
    apply_important_memory_view(root, USER, {}, text, featured, segments=segments, manifest=manifest)
    assert schedule(root)["merged"] == 1
    status, _, prompt = store.important_view(enabled=True, budget=24000)
    assert status["is_current"] and prompt == text
    assert status["segments"][0]["sources"] == [keep["id"]]
    store.edit_fragment("seven_days", keep["filename"], "已经改变")
    assert store.important_view(enabled=True, budget=24000)[0]["invalid_memory"] == ["M1"]


def test_failed_merge_transaction_does_not_lose_fragment_or_provenance(root, duplicates):
    with connection(root, USER, write=True) as db:
        db.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON memory_fragments "
                   "BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END")
    with pytest.raises(sqlite3.IntegrityError, match="fixture rollback"):
        schedule(root)
    assert not WorkLedger(root, USER).pending("archive")
    for ref, card in zip((KEEP, DUP), duplicates):
        sources = read_memory_sources(root, USER, memory_ref=ref)
        archive, = sources["archives"]
        assert archive["cards"][0]["card_id"] == card


def test_stale_merge_is_rejected_after_promotion(root, duplicates):
    store = MemoryStore(root, USER, {})
    assert schedule(root, "preview")["requested"] == 1
    store._promote_location(require_present(store.locate("重复.md")), "one_month", utc_now())
    assert schedule(root)["merged"] == 0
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
    assert schedule(root, "preview")["requested"] == 2
    assert schedule(root)["merged"] == 2
    assert store.locate("重复.md") is None and store.locate("保留.md")
    assert store.locate("永久甲.md") and not store.locate("永久乙.md")
    assert all(store.locate(name) for name in ("月", "关系", "状态甲", "状态乙"))


def test_no_expiration_uses_existing_temporary_tier_and_remains_eligible(root, duplicates):
    tiers = deepcopy(DEFAULT_TIERS)
    tiers["seven_days"]["days"] = None
    store = MemoryStore(root, USER, {"memory": {"tiers": tiers}})
    new = store.create_fragment("seven_days", "无期限", BODY)
    assert new["expires_at"] is None and new["tier"] == "seven_days"
    store.set_important_view_sources(["无期限"])
    assert store.important_view_status()["is_current"] and not store.integrity_issues()
    stats = execute_memory_defrag(root, USER, cancel_event=None, config={
        "memory": {"tiers": tiers, "fragment_maintenance": "exact"},
    })
    assert stats["merged"] == 2 and stats["archive_pending"] == 0
    assert store.locate("保留.md") and not store.locate("重复.md") and not store.locate("无期限.md")
    assert store.important_view_status()["is_current"] and not store.integrity_issues()


def test_two_processes_share_online_and_scheduled_defrag_lease(root, duplicates):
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
            memory_writer_lease(root, USER)
    finally:
        lease.release()
    assert execute_memory_defrag(root, USER, cancel_event=None)["requested"] == 1


def test_forget_clears_old_report_that_may_contain_filenames(root, duplicates):
    with connection(root, USER, write=True) as db:
        db.execute("INSERT INTO memory_meta VALUES('defrag_duplicate_report',?)", (DUP,))
    MemoryStore(root, USER, {}).delete_fragment("seven_days", "重复.md")
    with connection(root, USER) as db:
        assert not db.execute("SELECT 1 FROM memory_meta WHERE key='defrag_duplicate_report'").fetchone()


def test_retired_duplicate_routes_cannot_scan_or_merge_even_with_valid_snapshot(root, duplicates):
    with connection(root, USER) as db:
        snapshot = pair_snapshot(*db.execute("SELECT * FROM memory_fragments ORDER BY id").fetchall())

    async def check():
        app = create_app(service=WebRunService(root))
        path = "/api/users/alice/memory/duplicates"
        fields = {"older_ref": KEEP, "newer_ref": DUP, "snapshot": snapshot, "confirmed": True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            assert (await client.get(path)).status_code == 404
            assert (await client.post(path + "/scan")).status_code in (404, 405)
            assert (await client.post(path + "/merge", json=fields)).status_code in (404, 405)
            assert (await client.get("/api/users/alice/memory/summary")).status_code == 200

    asyncio.run(check())
    with connection(root, USER) as db:
        assert not db.execute("SELECT 1 FROM memory_meta WHERE key='defrag_duplicate_report'").fetchone()
        assert db.execute("SELECT count(*) FROM memory_fragments").fetchone()[0] == 2
    assert not WorkLedger(root, USER).pending("archive")
