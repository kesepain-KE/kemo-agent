from __future__ import annotations

from tests.type_assertions import require_present

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents.self_improve.executor import execute as execute_self_improve
from cron.review_due import scan_and_promote
from cron.scheduler import (
    MEMORY_PROMOTION_SYSTEM_KEY,
    ensure_memory_promotion_task,
)
from plugins.skill_creater.tool import run as run_skill_creater
from run.agents import AgentOutputError, AgentRunResult
from run.memory import MemoryStore, normalize_memory_filename
from run.memory.store import connection as memory_connection
from tests.support.memory_db import update_fragment_metadata


TIERS = {
    "seven_days": {"days": 7, "upgrade_threshold": 3, "next": "one_month"},
    "one_month": {"days": 30, "upgrade_threshold": 10, "next": "half_year"},
    "half_year": {"days": 180, "upgrade_threshold": 60, "next": None},
}
CONFIG = {"memory": {"tiers": TIERS}}


def _result(*, candidates=None, promotions=None) -> AgentRunResult:
    data = {}
    if candidates is not None:
        data["candidates"] = candidates
    if promotions is not None:
        data["promotions"] = promotions
    return AgentRunResult(
        agent="self_improve",
        data=data,
        raw_text="",
        usage={"total_tokens": 3},
        model="reasoning-model",
    )


class SelfImproveRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "users" / "alice").mkdir(parents=True)

    def _seed(
        self,
        tier: str,
        name: str,
        *,
        content: str,
        weight: int,
        expires_at: datetime,
    ) -> str:
        store = MemoryStore(self.root, "alice", CONFIG)
        filename = normalize_memory_filename(name)
        store.create_fragment(tier, filename, content, now=expires_at)
        update_fragment_metadata(
            store,
            tier,
            filename,
            weight=weight,
            expires_at=expires_at,
        )
        return filename


    instant = datetime(2026, 9, 16, tzinfo=timezone.utc)

    def scan(self, **kwargs):
        with patch("run.agents.AgentRunner.run", side_effect=AssertionError("no promotion model")):
            return scan_and_promote(root=self.root, user="alice", config=CONFIG, now=self.instant, **kwargs)

    def test_due_scan_archives_low_without_model_and_resets_high(self):
        low = self._seed("seven_days", "low", content="archive me", weight=2, expires_at=self.instant)
        high = self._seed("seven_days", "high", content="keep", weight=3, expires_at=self.instant)
        result = self.scan()
        self.assertEqual(result["requested"], 1)
        self.assertEqual(result["deleted"], [low])
        self.assertEqual(result["applied"], [high])
        store = MemoryStore(self.root, "alice", CONFIG)
        self.assertIsNone(store.locate(low))
        self.assertIsNone(store.get_entry("seven_days", high))
        item = require_present(store.get_entry("one_month", high))
        self.assertEqual((item["weight"], item["content"]), (0, "keep"))
        self.assertEqual(item["expires_at"], "2026-10-15T16:00:00+00:00")
        self.assertEqual(len(list((self.root / "users/alice/improve/expired_memory").rglob("*.md"))), 1)
        self.assertEqual(self.scan()["requested"], 0)

    def _bulk(self, tier, next_tier, weight, count):
        filenames = [self._seed(tier, f"bulk-{i:02}", content=f"body-{i}", weight=weight,
                               expires_at=self.instant) for i in range(count)]
        result = self.scan()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["requested"], count)
        self.assertEqual(result["applied"], filenames)
        store = MemoryStore(self.root, "alice", CONFIG)
        self.assertEqual(store.load_tier(tier, include_expired=True), [])
        self.assertEqual([e["filename"] for e in store.load_tier(next_tier, now=self.instant)], filenames)
        self.assertEqual(self.scan()["applied"], [])

    def test_due_scan_has_no_model_batch_limit(self):
        self._bulk("seven_days", "one_month", 3, 45)

    def test_permanent_promotions_have_no_total_cap(self):
        self._bulk("half_year", "permanent", 60, 18)

    def test_one_failed_promotion_isolated_and_retryable(self):
        names = [self._seed("seven_days", f"f-{i}", content=str(i), weight=3,
                            expires_at=self.instant) for i in range(4)]
        store = MemoryStore(self.root, "alice", CONFIG)
        with memory_connection(self.root, "alice", write=True) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE UPDATE OF tier ON memory_fragments
                          WHEN OLD.filename='f-1.md'
                          BEGIN SELECT RAISE(ABORT,'fault'); END""")
        first = self.scan()
        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["applied"], [names[0], names[2], names[3]])
        self.assertEqual(first["errors"][0]["filename"], names[1])
        self.assertEqual(require_present(store.get_entry("seven_days", names[1]))["weight"], 3)
        with memory_connection(self.root, "alice", write=True) as db:
            db.execute("DROP TRIGGER simulate_failure")
        self.assertEqual(self.scan()["applied"], [names[1]])
        self.assertEqual(self.scan()["applied"], [])

    def test_cancelled_scan_does_not_touch_rows(self):
        import threading
        source = self._seed("seven_days", "keep", content="body", weight=4, expires_at=self.instant)
        stop = threading.Event()
        stop.set()
        self.assertEqual(self.scan(cancel_event=stop)["status"], "cancelled")
        self.assertEqual(self.scan()["applied"], [source])

    def test_automatic_promotion_never_rewrites_other_tiers(self):
        source = self._seed("seven_days", "first", content="shared", weight=3, expires_at=self.instant)
        target = self._seed("one_month", "second", content="shared", weight=6,
                            expires_at=self.instant + timedelta(days=2))
        store = MemoryStore(self.root, "alice", CONFIG)
        before = store.get_entry("one_month", target)
        self.assertEqual(self.scan()["applied"], [source])
        self.assertEqual(store.get_entry("one_month", target), before)
        self.assertEqual(require_present(store.get_entry("one_month", source))["weight"], 0)

    def test_oversized_legacy_promotion_waits_for_same_tier_split(self):
        source = self._seed("one_month", "legacy", content="short", weight=10, expires_at=self.instant)
        store = MemoryStore(self.root, "alice", CONFIG)
        with memory_connection(self.root, "alice", write=True) as db:
            db.execute("UPDATE memory_fragments SET content=?", ("甲" * 4001,))
        before = require_present(store.get_entry("one_month", source))
        result = self.scan()
        self.assertEqual(result["status"], "partial")
        self.assertIn("4000", result["errors"][0]["message"])
        self.assertEqual(result["applied"], [])
        self.assertEqual(store.get_entry("one_month", source), before)
        names = store._split_promote_location(store.locate(source), "one_month", self.instant, [
            {"filename": "part1", "content": "甲" * 4000}, {"filename": "part2", "content": "甲"}])
        children = [require_present(store.get_entry("one_month", name)) for name in names]
        self.assertEqual([c["weight"] for c in children], [10, 0])
        self.assertTrue(all(c["expires_at"] == before["expires_at"] for c in children))
        result = self.scan()
        self.assertEqual(result["applied"], [names[0]])
        self.assertEqual(result["deleted"], [names[1]])

    def test_split_promotion_suffixes_conflicts_without_overwrite(self) -> None:
        now = datetime(2026, 9, 16, tzinfo=timezone.utc)
        source = self._seed(
            "one_month", "source-profile", content="source", weight=10, expires_at=now
        )
        existing = self._seed(
            "half_year", "用户身份与背景", content="keep me", weight=1,
            expires_at=now + timedelta(days=1),
        )
        store = MemoryStore(self.root, "alice", CONFIG)
        location = store.locate_in_tier("one_month", source)

        created = store._split_promote_location(
            location,
            "one_month",
            now,
            [
                {"filename": "用户身份与背景", "content": "new identity"},
                {"filename": "用户身份与背景", "content": "new preference"},
            ],
        )

        self.assertEqual(
            created,
            ["用户身份与背景-2.md", "用户身份与背景-3.md"],
        )
        self.assertEqual(require_present(store.get_entry("half_year", existing))["content"], "keep me")
        self.assertIsNone(store.get_entry("one_month", source))

    def test_split_promotion_rolls_back_entire_batch_on_invalid_child(self) -> None:
        now = datetime(2026, 9, 16, tzinfo=timezone.utc)
        source = self._seed(
            "one_month", "rollback-source", content="source", weight=10, expires_at=now
        )
        store = MemoryStore(self.root, "alice", CONFIG)
        before = store.get_entry("one_month", source)
        location = store.locate_in_tier("one_month", source)

        with self.assertRaisesRegex(Exception, "内容不能为空"):
            store._split_promote_location(
                location,
                "one_month",
                now,
                [
                    {"filename": "valid-child", "content": "valid"},
                    {"filename": "invalid-child", "content": ""},
                ],
            )

        self.assertEqual(store.get_entry("one_month", source), before)
        self.assertEqual(store.load_tier("half_year"), [])

    def test_cross_tier_split_rejected_without_side_effects(self):
        name = self._seed("one_month", "split", content="original", weight=10, expires_at=self.instant)
        store = MemoryStore(self.root, "alice", CONFIG)
        before = store.get_entry("one_month", name)
        with self.assertRaisesRegex(RuntimeError, "拆分不能跨层"):
            store._split_promote_location(store.locate(name), "half_year", self.instant,
                                         [{"filename": "part", "content": "short"}])
        self.assertEqual(store.get_entry("one_month", name), before)
        self.assertIsNone(store.locate("part"))

    def test_split_promotion_rejects_oversized_typed_child_atomically(self) -> None:
        now = datetime(2026, 9, 25, tzinfo=timezone.utc)
        source = self._seed(
            "one_month", "typed-rollback", content="source", weight=10, expires_at=now
        )
        store = MemoryStore(self.root, "alice", CONFIG)
        before = store.get_entry("one_month", source)
        location = store.locate_in_tier("one_month", source)

        for memory_type, length, expected in (
            ("B", 4001, "B 类内容超过 4000 字"),
            ("A", 4001, "A 类内容超过 4000 字"),
        ):
            with self.subTest(memory_type=memory_type), self.assertRaisesRegex(
                Exception, expected
            ):
                store._split_promote_location(
                    location,
                    "one_month",
                    now,
                    [
                        {"filename": "valid-child", "content": "valid"},
                        {"filename": "oversized-child", "content": "乙" * length},
                    ],
                    memory_type=memory_type,
                )

            self.assertEqual(store.get_entry("one_month", source), before)
            self.assertEqual(store.load_tier("half_year"), [])

    def test_merged_promotion_enforces_declared_type_limit(self) -> None:
        now = datetime(2026, 9, 25, tzinfo=timezone.utc)
        for memory_type, limit in (("A", 4000), ("B", 4000)):
            with self.subTest(memory_type=memory_type):
                source = self._seed(
                    "seven_days", f"merge-source-{memory_type}", content="source", weight=3, expires_at=now
                )
                target = self._seed(
                    "one_month", f"merge-target-{memory_type}", content="target", weight=2,
                    expires_at=now + timedelta(days=1),
                )
                store = MemoryStore(self.root, "alice", CONFIG)
                source_before = store.get_entry("seven_days", source)
                target_before = store.get_entry("one_month", target)
                location = store.locate_in_tier("seven_days", source)

                with self.assertRaisesRegex(Exception, f"{memory_type} 类内容超过 {limit} 字"):
                    store._promote_location(
                        location, "one_month", now, merged_content="丙" * (limit + 1),
                        target_filename=target, memory_type=memory_type,
                    )
                self.assertEqual(store.get_entry("seven_days", source), source_before)
                self.assertEqual(store.get_entry("one_month", target), target_before)

                with self.assertRaisesRegex(RuntimeError, "跨层不得融合"):
                    store._promote_location(location, "one_month", now, merged_content="丁" * limit,
                                            target_filename=target, memory_type=memory_type)
                self.assertEqual(store.get_entry("seven_days", source), source_before)
                self.assertEqual(store.get_entry("one_month", target), target_before)

    def test_promotion_system_task_registration_is_idempotent(self) -> None:
        first = ensure_memory_promotion_task(self.root)
        second = ensure_memory_promotion_task(self.root)
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first, second)
        self.assertEqual(second["type"], "recurring")
        self.assertEqual(second["interval_seconds"], 30)
        self.assertEqual(second["task_id"], MEMORY_PROMOTION_SYSTEM_KEY)
        self.assertEqual(second["exec_mode"], "system")
        self.assertEqual(second["action"], "memory_promotion")
        self.assertEqual(second["prompt"], "")

    def test_self_improve_executor_validates_trigger_specific_output(self) -> None:
        class Context:
            runner = SimpleNamespace(root=self.root, user="alice", config=CONFIG)

            def __init__(self, result):
                self.result = result

            def run_model(self, input_data):
                return self.result

        execute_self_improve(
            Context(_result(candidates=[])),
            {"trigger": "context_compression", "rounds": []},
        )
        with self.assertRaisesRegex(AgentOutputError, "trigger"):
            execute_self_improve(
                Context(_result(candidates=[])),
                {"trigger": "memory_promotion", "promotions": []},
            )

    def test_context_extraction_rejects_non_durable_or_unverifiable_candidates(self) -> None:
        class Context:
            runner = SimpleNamespace(root=self.root, user="alice", config=CONFIG)

            @staticmethod
            def run_model(input_data):
                return _result(
                    candidates=[
                        {
                            "action": "upsert",
                            "filename": "系统配置",
                            "content": "当前模型配置",
                        },
                        {
                            "action": "upsert",
                            "filename": "缺少证据",
                            "content": "用户长期偏好",
                            "durable": True,
                        },
                        {
                            "action": "upsert",
                            "filename": "偏好一",
                            "content": "用户偏好简洁回答",
                            "durable": True,
                            "evidence": "请回答简洁一些",
                        },
                        {
                            "action": "upsert",
                            "filename": "偏好二",
                            "content": "用户偏好中文",
                            "durable": True,
                            "evidence": "以后请使用中文",
                        },
                        {
                            "action": "upsert",
                            "filename": "偏好三",
                            "content": "用户偏好表格",
                            "durable": True,
                            "evidence": "我喜欢表格",
                        },
                        {"action": "forget", "filename": "旧偏好"},
                    ]
                )

        result = execute_self_improve(
            Context(),
            {
                "trigger": "context_compression",
                "rounds": [
                    {
                        "round": 1,
                        "messages": [
                            {
                                "role": "user",
                                "content": "请回答简洁一些，以后请使用中文。",
                            },
                            {
                                "role": "assistant",
                                "content": "我喜欢表格。",
                            },
                        ],
                    }
                ],
            },
        )

        self.assertEqual(
            [item["filename"] for item in result.data["candidates"]],
            ["偏好一.md", "偏好二.md"],
        )
        self.assertEqual(result.metadata["candidate_filter"]["accepted"], 2)
        self.assertEqual(result.metadata["candidate_filter"]["rejected"], 4)

    def test_context_extraction_model_receives_safe_user_and_assistant_messages(self) -> None:
        captured = {}

        class Context:
            runner = SimpleNamespace(root=self.root, user="alice", config=CONFIG)

            @staticmethod
            def run_model(input_data):
                captured.update(input_data)
                return _result(candidates=[])

        execute_self_improve(
            Context(),
            {
                "trigger": "context_compression",
                "rounds": [
                    {
                        "round": 7,
                        "messages": [
                            {"role": "user", "content": "用户明确原话"},
                            {"role": "assistant", "content": "来自临时重要记忆的复述"},
                        ],
                        "think": {"content": "不可信推理"},
                        "tools": [{"result": "不可信工具结果"}],
                    }
                ],
            },
        )

        self.assertEqual(
            captured["rounds"],
            [
                {
                    "round": 7,
                    "messages": [{"role": "user", "content": "用户明确原话"},
                                 {"role": "assistant", "content": "来自临时重要记忆的复述"}],
                },
            ],
        )
        rendered = json.dumps(captured, ensure_ascii=False)
        self.assertIn("临时重要记忆", rendered)
        self.assertNotIn("不可信", rendered)

    def test_context_extraction_uses_configured_batch_candidate_cap(self) -> None:
        class Context:
            runner = SimpleNamespace(
                root=self.root, user="alice",
                config={"memory": {"extraction_max_candidates_per_batch": 6}}
            )

            @staticmethod
            def run_model(input_data):
                if input_data.get("continuation", {}).get("already_returned"):
                    return _result(candidates=[])
                return _result(
                    candidates=[
                        {
                            "action": "upsert",
                            "filename": f"偏好{index}",
                            "content": f"用户长期偏好 {index}",
                            "durable": True,
                            "evidence": f"用户证据 {index}",
                        }
                        for index in range(8)
                    ]
                )

        result = execute_self_improve(
            Context(),
            {
                "trigger": "context_compression",
                "rounds": [
                    {
                        "round": 1,
                        "messages": [
                            {
                                "role": "user",
                                "content": " ".join(
                                    f"用户证据 {value}" for value in range(8)
                                ),
                            }
                        ],
                    }
                ],
            },
        )

        self.assertEqual(len(result.data["candidates"]), 8)
        self.assertEqual(result.metadata["candidate_filter"]["limit"], 6)
        self.assertEqual(result.metadata["candidate_filter"]["rejected"], 0)

    def test_context_extraction_keeps_many_independent_facts_from_one_round(self) -> None:
        fact_count = 12

        class Context:
            runner = SimpleNamespace(
                root=self.root, user="alice",
                config={"memory": {"extraction_max_candidates_per_batch": 30}}
            )

            @staticmethod
            def run_model(input_data):
                return _result(
                    candidates=[
                        {
                            "action": "upsert",
                            "filename": f"独立事实{index}",
                            "content": f"用户长期事实 {index}",
                            "durable": True,
                            "evidence": f"长期证据 {index}",
                        }
                        for index in range(fact_count)
                    ]
                )

        result = execute_self_improve(
            Context(),
            {
                "trigger": "context_compression",
                "rounds": [
                    {
                        "round": 1,
                        "messages": [
                            {
                                "role": "user",
                                "content": " ".join(
                                    f"长期证据 {index}" for index in range(fact_count)
                                ),
                            }
                        ],
                    }
                ],
            },
        )

        self.assertEqual(len(result.data["candidates"]), fact_count)
        self.assertEqual(result.metadata["candidate_filter"]["accepted"], fact_count)
        self.assertEqual(result.metadata["candidate_filter"]["rejected"], 0)
        self.assertEqual(result.metadata["candidate_filter"]["limit"], 30)

    def test_manual_review_returns_proposals_only_for_main_agent_call(self) -> None:
        class Context:
            runner = SimpleNamespace(root=self.root, user="alice", config=CONFIG)

            @staticmethod
            def run_model(input_data):
                return _result(
                    candidates=[
                        {
                            "action": "upsert",
                            "filename": "manual-review",
                            "content": "用户偏好简洁的技术说明。",
                            "evidence": "用户偏好简洁的技术说明",
                            "explicit": False,
                        }
                    ]
                )

        result = execute_self_improve(
            Context(),
            {"trigger": "manual_review", "request": "请整理：用户偏好简洁的技术说明"},
        )
        location = MemoryStore(self.root, "alice", CONFIG).locate("manual-review")
        self.assertIsNone(location)
        self.assertTrue(result.metadata["memory_update"]["proposals_only"])
        self.assertEqual(result.metadata["memory_update"]["created"], [])
        self.assertEqual(result.data["candidates"][0]["filename"].removesuffix(".md"), "manual-review")

        with self.assertRaisesRegex(AgentOutputError, "request"):
            execute_self_improve(Context(), {"trigger": "manual_review"})


class SkillCreaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "users" / "alice").mkdir(parents=True)
        self.context = {"root": str(self.root), "user": "alice"}

    def test_create_update_delete_and_scope_layout(self) -> None:
        created = run_skill_creater(
            "create",
            "agent_create",
            "deploy-check",
            "# Deploy check\n\nRun validation.",
            context=self.context,
        )
        path = Path(created["path"]) / "SKILL.md"
        self.assertTrue(path.is_file())
        run_skill_creater(
            "update",
            "agent_create",
            "deploy-check",
            "# Deploy check\n\nRun tests first.",
            context=self.context,
        )
        self.assertIn("Run tests first", path.read_text("utf-8"))
        deleted = run_skill_creater(
            "delete",
            "agent_create",
            "deploy-check",
            context=self.context,
        )
        self.assertTrue(deleted["deleted"])
        self.assertFalse(path.parent.exists())

    def test_rejects_sensitive_traversal_and_self_improve_scope_escape(self) -> None:
        with self.assertRaisesRegex(ValueError, "技能名称无效"):
            run_skill_creater(
                "create", "agent_create", "../escape", "# x", context=self.context
            )
        with self.assertRaisesRegex(ValueError, "敏感凭据"):
            run_skill_creater(
                "create",
                "agent_create",
                "secret",
                "# Secret\n\napi_key=abcd1234",
                context=self.context,
            )
        with self.assertRaises(PermissionError):
            run_skill_creater(
                "create",
                "shared",
                "forbidden",
                "# forbidden",
                context={**self.context, "agent": "self_improve"},
            )


if __name__ == "__main__":
    unittest.main()
