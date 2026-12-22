from __future__ import annotations

from tests.type_assertions import require_present

import asyncio
from pathlib import Path
import tempfile
import unittest

import httpx

from run.memory import MemoryStore
from web.app import create_app
from web.service import WebRunService


class MemoryApiContractTests(unittest.TestCase):
    def test_source_endpoint_is_explicit_user_scoped_and_does_not_return_text(self) -> None:
        from run.cards import CardStore
        from run.history import delete_session
        from run.memory.sources import HistorySourceBatch

        async def exercise(root: Path) -> None:
            (root / "config").mkdir()
            (root / "config/global_config.yaml").write_text("schema_version: 1\n", "utf-8")
            for user in ("alice", "bob"):
                (root / "users" / user).mkdir(parents=True)
            history = CardStore(root, "alice")
            state = history.ensure_session("web", "qa")
            card = history.append("web", "qa", "round", "user_text", {"text": "仅历史读取原文"}, level="initial")
            from run.memory import local_day
            MemoryStore(root, "alice", {}).upsert_candidates([
                {"filename": "定位.md", "content": "记忆的正文", "evidence_rounds": [card.seq]},
            ], history_sources=HistorySourceBatch(("web", "qa", state["generation"]), local_day(), {
                card.seq: (card.card_id, card.seq, "user_text", "initial", local_day()),
            }))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(service=WebRunService(root)), raise_app_exceptions=False),
                base_url="http://localhost",
            ) as client:
                params = {"tier": "seven_days", "filename": "定位.md"}
                prefix = "/api/users/alice/memory"
                sourced = await client.get(prefix + "/sources", params=params)
                assert sourced.status_code == 200, sourced.text
                assert sourced.headers["Cache-Control"] == "private, no-store"
                group = sourced.json()["archives"][0]
                assert group["cards"][0]["card_id"] == card.card_id
                assert "content" not in sourced.text and "仅历史读取原文" not in sourced.text
                assert "记忆的正文" not in sourced.text and "title" not in group
                assert (await client.get("/api/users/bob/memory/sources", params=params)).status_code == 404
                assert (await client.get("/api/users/bob/memory/sources", params={
                    **params, "archive_id": group["archive_id"],
                })).status_code == 400
                assert "archives" not in (await client.get(prefix + "/item", params=params)).json()
                assert delete_session(root, "alice", "web", "qa") == 1
                after = (await client.get(prefix + "/sources", params=params)).json()
                assert after["status"] == "sources_unavailable" and after["archives"] == []
                assert (await client.get(prefix + "/item", params=params)).json()["content"] == "记忆的正文"

        with tempfile.TemporaryDirectory(prefix="kemo-memory-sources-contract-") as directory:
            asyncio.run(exercise(Path(directory)))

    def test_classification_status_uses_current_authorized_body_and_hides_stale_tags(self) -> None:
        from run.memory import connection
        from run.memory.catalog import classify, update_catalog

        async def exercise(root: Path) -> None:
            (root / "config").mkdir()
            (root / "config/global_config.yaml").write_text("schema_version: 1", "utf-8")
            (root / "users/alice").mkdir(parents=True)
            store = MemoryStore(root, "alice", {})
            tags = ["构建", "部署", "验证", "版本", "项目", "自动化"]
            store.create_fragment("seven_days", "任务", "准备构建", domain="state")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(service=WebRunService(root))),
                base_url="http://localhost",
            ) as client:
                async def check(state, expected, count):
                    prefix = "/api/users/alice/memory"
                    item = (await client.get(prefix + "/summary")).json()["items"][0]
                    assert item["tags"] == expected and item["classification_state"] == state
                    lifecycle = (await client.get(prefix + "/important")).json()["lifecycle"]
                    assert lifecycle["classification_pending"] == count
                await check("missing", [], 1)
                with connection(root, "alice", write=True) as db:
                    classify(db, db.execute("SELECT * FROM memory_fragments").fetchone(), tags, "medium")
                await check("classified", tags, 0)
                store.edit_fragment("seven_days", "任务", "开始验证")
                await check("stale", [], 1)
                update_catalog(root, "alice", id=1, revision=2, action="classify", tags=tags, importance="high")
                await check("protected", tags, 0)
                update_catalog(root, "alice", id=1, revision=3, action="pause")
                await check("paused", [], 0)

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(exercise(Path(directory)))

    def test_summary_search_matches_full_text_before_truncation(self) -> None:
        async def exercise(root: Path) -> None:
            (root / "config").mkdir()
            (root / "config/global_config.yaml").write_text('{"schema_version": 1}', "utf-8")
            for user in ("alice", "bob"):
                (root / "users" / user).mkdir(parents=True)
            store = MemoryStore(root, "alice", {})
            body = "甲" * 159 + "跨界" + "乙" * 3835 + "尾.Ab"
            assert len(body) == 4000
            store.create_fragment("permanent", "日程.md", body)
            short = "丙" * 40 + "可见内容"
            store.create_fragment("seven_days", "短期.md", short)
            service = WebRunService(root)
            url = "/api/users/alice/memory/summary"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(service=service)), base_url="http://localhost",
            ) as client:
                async def search(text, path=url):
                    response = await client.post(path, json={"query": text})
                    assert response.status_code == 200, response.text
                    assert response.headers["Cache-Control"] == "private, no-store"
                    return response.json()["items"]

                summary = (await client.get(url)).json()
                entry = next(i for i in summary["items"] if i["tier"] == "permanent")
                assert entry["preview"] == body[:160] and entry["truncated"]
                before = store.get_entry("permanent", "日程.md")
                for term in ("跨界", "  尾.aB  "):
                    hit, = await search(term)
                    assert hit["id"] == entry["id"] and hit["truncated"]
                    assert term.strip().lower() in hit["preview"].lower()
                    assert len(hit["preview"]) <= 160 and "content" not in hit
                brief, = await search("可见内容")
                assert brief["preview"] == short and not brief["truncated"]
                assert not await search("尾.Ab", url.replace("alice", "bob"))
                assert not await search("尾.*")
                assert len(await search(" ")) == 2
                assert store.get_entry("permanent", "日程.md") == before
                ref = {"id": entry["id"], "revision": entry["revision"]}
                service.memory_catalog("alice", {**ref, "action": "classify", "importance": "high",
                    "tags": ["安排", "会议", "项目", "提醒", "时间", "流程"]}, write=True)
                tagged, = await search("会议")
                assert tagged["id"] == entry["id"]
                service.memory_catalog("alice", {**ref, "revision": tagged["revision"], "action": "pause"}, write=True)
                assert not await search("会议") and not await search("尾.Ab")
                paused, = await search("日程")
                assert paused["paused"] and not paused["preview"] and not paused["tags"]

        with tempfile.TemporaryDirectory(prefix="kemo-memory-search-") as directory:
            asyncio.run(exercise(Path(directory)))

    def test_four_tiers_read_update_delete_and_user_isolation(self) -> None:
        async def exercise(root: Path) -> None:
            (root / "config").mkdir()
            (root / "config/global_config.yaml").write_text('{"schema_version": 1}', "utf-8")
            for user in ("alice", "bob"):
                (root / "users" / user).mkdir(parents=True)
            store = MemoryStore(root, "alice", {})
            tiers = ("seven_days", "one_month", "half_year", "permanent")
            for tier in tiers:
                store.create_fragment(tier, f"合同 {tier}.md", f"Original {tier}")
            app = create_app(service=WebRunService(root))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://localhost",
            ) as client:
                summary = await client.get("/api/users/alice/memory/summary")
                self.assertEqual(summary.status_code, 200, summary.text)
                self.assertEqual(summary.json()["summary"]["total"], 4)
                self.assertEqual({item["tier"] for item in summary.json()["items"]}, set(tiers))
                for tier in tiers:
                    with self.subTest(tier=tier):
                        filename = f"合同 {tier}.md"
                        params = {"tier": tier, "filename": filename}
                        before = store.get_entry(tier, filename)
                        endpoint = "/api/users/alice/memory/item"
                        detail = await client.get(endpoint, params=params)
                        self.assertEqual(detail.status_code, 200, detail.text)
                        self.assertEqual(detail.json()["memory_ref"], f"{tier}:{filename}")
                        for field in ("weighted_today", "weight_locked_today", "weight_day", "weight_timezone"):
                            self.assertIn(field, detail.json())
                        await client.get(endpoint, params=params)
                        for field, value in (("weight", 99), ("actor", "owner"), ("expires_at", None)):
                            forged = await client.put(endpoint, params={"filename": filename},
                                                      json={"tier": tier, "content": "伪造", field: value})
                            self.assertIn(forged.status_code, (400, 422), forged.text)
                        self.assertEqual(store.get_entry(tier, filename), before)
                        other = await client.get("/api/users/bob/memory/item", params=params)
                        self.assertEqual(other.status_code, 404, other.text)
                        response = await client.put(
                            endpoint, params={"filename": filename},
                            json={"tier": tier, "content": f"Updated {tier}"},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()["tier"], tier)
                        self.assertEqual(response.json()["content"], f"Updated {tier}")
                        self.assertEqual(require_present(store.get_entry(tier, filename))["content"], f"Updated {tier}")
                        blank = await client.put(
                            endpoint, params={"filename": filename}, json={"tier": tier, "content": "  "},
                        )
                        self.assertEqual(blank.status_code, 400, blank.text)
                        deleted = await client.delete(endpoint, params=params)
                        self.assertEqual(deleted.status_code, 200, deleted.text)
                        self.assertTrue(deleted.json()["deleted"])
                        self.assertEqual((await client.get(endpoint, params=params)).status_code, 404)
                self.assertEqual((await client.get("/api/users/alice/memory/summary")).json()["summary"]["total"], 0)
                created = await client.put(
                    "/api/users/alice/memory/item", params={"filename": "长期事实.md"},
                    json={"tier": "permanent", "content": "Explicit long term fact"},
                )
                self.assertEqual(created.status_code, 200, created.text)
                self.assertEqual(created.json()["tier"], "permanent")
                downgraded = await client.put(
                    "/api/users/alice/memory/item", params={"filename": "长期事实.md"},
                    json={"tier": "seven_days", "content": "Changed fact"},
                )
                self.assertEqual(downgraded.status_code, 400, downgraded.text)
                self.assertEqual(require_present(store.get_entry("permanent", "长期事实.md"))["content"], "Explicit long term fact")

        with tempfile.TemporaryDirectory(prefix="kemo-memory-contract-") as directory:
            asyncio.run(exercise(Path(directory)))
