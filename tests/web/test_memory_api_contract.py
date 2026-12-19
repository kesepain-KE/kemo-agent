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
