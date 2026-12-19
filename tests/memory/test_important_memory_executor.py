from __future__ import annotations

from hashlib import sha256
from tests.type_assertions import require_present

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agents.memory_temporary_important.executor import _important_output_limit, execute
from run.agents import AgentOutputError, AgentRunResult
from run.memory import MemoryStore


class _Context:
    def __init__(
        self,
        root: Path,
        content: object,
        *,
        featured: object | None = None,
        extra: dict | None = None,
        injection_limit: int = 2000,
        output_limit: int = 20000,
    ) -> None:
        self.runner = SimpleNamespace(
            root=root,
            user="alice",
            config={
                "memory": {
                    "important_memory_max_chars": injection_limit,
                    "important_memory_output_max_chars": output_limit,
                }
            },
        )
        self.content = content
        self.featured = [] if featured is None else featured
        self.extra = extra or {}
        self.calls: list[dict[str, object]] = []

    def run_model(self, input_data):
        self.calls.append(input_data)
        return AgentRunResult(
            agent="memory_temporary_important",
            data={
                "content": self.content,
                "featured": self.featured,
                **self.extra,
            },
            raw_text="",
            usage={"total_tokens": 1},
            model="mock",
        )


class ImportantMemoryExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "users" / "alice").mkdir(parents=True)
        self.path = self.root / "users" / "alice" / "memory_temporary_important.md"

    def _store(self) -> MemoryStore:
        return MemoryStore(
            self.root,
            "alice",
            {"memory": {"important_memory_max_chars": 2000}},
        )

    def test_nonempty_output_is_written_and_empty_output_restores_placeholder(
        self,
    ) -> None:
        self._store().create_fragment("seven_days", "profile", "concise")
        execute(
            _Context(self.root, "# Profile\n\n- concise", featured=[{"tier": "seven_days", "filename": "profile.md"}]), {"trigger": "periodic_scan"}
        )
        self.assertEqual(self.path.read_text("utf-8").strip(), "# Profile\n\n- concise")

        execute(_Context(self.root, ""), {"trigger": "daily_consolidate"})
        self.assertTrue(self.path.is_file())
        self.assertIn("暂无可提取的重要记忆", self.path.read_text("utf-8"))

    def test_output_above_prompt_budget_is_written_without_repair(self) -> None:
        self._store().create_fragment("seven_days", "example", "source")
        content = "x" * 20000
        context = _Context(
            self.root,
            content,
            injection_limit=5000,
            output_limit=20000, featured=[{"tier": "seven_days", "filename": "example.md"}],
        )
        result = execute(context, {"trigger": "daily_consolidate"})
        self.assertEqual(self.path.read_text("utf-8").rstrip("\n"), content)
        self.assertEqual(len(context.calls), 1)
        self.assertNotIn("automatic_repair", result.metadata)

    def test_output_above_hard_limit_is_rejected_without_overwrite(self) -> None:
        self.path.write_text("original", "utf-8")
        context = _Context(
            self.root,
            "x" * 20001,
            injection_limit=5000,
            output_limit=20000,
        )
        with self.assertRaisesRegex(AgentOutputError, "超过输出上限"):
            execute(
                context,
                {"trigger": "daily_consolidate"},
            )
        self.assertEqual(self.path.read_text("utf-8"), "original")
        self.assertEqual(len(context.calls), 1)

    def test_output_limit_defaults_and_invalid_values(self) -> None:
        self.assertEqual(_important_output_limit({}), 24000)
        self.assertEqual(_important_output_limit({"memory": {}}), 24000)
        self.assertEqual(
            _important_output_limit(
                {"memory": {"important_memory_output_max_chars": 12345}}
            ),
            12345,
        )
        for invalid in (0, -1, True, "24000"):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    _important_output_limit(
                        {"memory": {"important_memory_output_max_chars": invalid}}
                    ),
                    24000,
                )

    def test_periodic_view_keeps_source_in_regular_prompt_as_reinforcement(
        self,
    ) -> None:
        store = self._store()
        result = store.upsert_candidates(
            [{"filename": "沟通偏好", "content": "用户偏好简洁回复。"}],
        )
        filename = result["created"][0]

        execute(
            _Context(
                self.root,
                "# 临时重要记忆\n\n- 用户偏好简洁回复。",
                featured=[{"tier": "seven_days", "filename": filename}],
            ),
            {"trigger": "periodic_scan"},
        )

        self.assertIsNotNone(store.locate_in_tier("seven_days", filename))
        self.assertEqual(store.load_important_view_sources(), {filename})
        self.assertTrue(store.important_view_is_current())
        self.assertEqual(require_present(store.get_entry("seven_days", filename))["weight"], 0)
        selection = store.select_tier_for_prompt("seven_days", max_files=10)
        self.assertEqual(selection.selected_ids, (filename,))
        self.assertEqual(selection.original_items, 1)
        self.assertEqual(selection.injected_items, 1)

        store.upsert_candidates(
            [{"action": "revise", "memory_ref": f"seven_days:{filename}", "content": "用户偏好非常简洁的回复。",
              "expected_content_hash": sha256("用户偏好简洁回复。".encode()).hexdigest()}],
        )
        self.assertEqual(store.load_important_view_sources(), set())
        self.assertFalse(store.important_view_is_current())
        refreshed = store.select_tier_for_prompt("seven_days", max_files=10)
        self.assertEqual(refreshed.selected_ids, (filename,))

    def test_featured_one_month_fragment_remains_in_regular_prompt(self) -> None:
        store = self._store()
        filename = "远程部署约束.md"
        store.create_fragment(
            "one_month",
            filename,
            "远程部署必须保留完整原始配置与更新步骤。",
        )

        execute(
            _Context(
                self.root,
                "# 临时重要记忆\n\n- 远程部署需要谨慎更新。",
                featured=[{"tier": "one_month", "filename": filename}],
            ),
            {"trigger": "periodic_scan"},
        )

        self.assertEqual(store.load_important_view_sources(), {filename})
        self.assertTrue(store.important_view_is_current())
        selection = store.select_tier_for_prompt("one_month", max_files=10)
        self.assertEqual(selection.selected_ids, (filename,))
        self.assertIn("完整原始配置与更新步骤", selection.text)

    def test_unique_high_confidence_featured_filename_typo_is_corrected(self) -> None:
        store = self._store()
        filename = store.upsert_candidates(
            [
                {
                    "filename": "kemo-adapter-api 推送工作流程",
                    "content": "推送前先完成测试。",
                }
            ]
        )["created"][0]

        result = execute(
            _Context(
                self.root,
                "# 临时重要记忆\n\n- 推送前先完成测试。",
                featured=[
                    {
                        "tier": "seven_days",
                        "filename": "kemo-adapter-api 推送工作流.md",
                    }
                ],
            ),
            {"trigger": "periodic_scan"},
        )

        update = result.metadata["important_memory_update"]
        self.assertEqual(update["featured"], [filename])
        self.assertEqual(update["reference_corrections"][0]["resolved"], filename)
        self.assertEqual(store.load_important_view_sources(), {filename})

    def test_ambiguous_featured_filename_typo_is_rejected(self) -> None:
        store = self._store()
        store.upsert_candidates(
            [
                {"filename": "项目流程甲", "content": "甲流程。"},
                {"filename": "项目流程乙", "content": "乙流程。"},
            ]
        )
        with self.assertRaisesRegex(AgentOutputError, "来源不存在"):
            execute(
                _Context(
                    self.root,
                    "# 临时重要记忆\n\n- 项目流程。",
                    featured=[{"tier": "seven_days", "filename": "项目流程.md"}],
                ),
                {"trigger": "periodic_scan"},
            )

    def test_one_stale_source_invalidates_view_without_hiding_regular_fragments(
        self,
    ) -> None:
        store = self._store()
        created = store.upsert_candidates(
            [
                {"filename": "沟通偏好", "content": "用户偏好简洁回复。"},
                {"filename": "项目约束", "content": "项目必须兼容 Linux。"},
            ],
        )["created"]

        execute(
            _Context(
                self.root,
                "# 临时重要记忆\n\n- 简洁回复\n- 兼容 Linux",
                featured=[
                    {"tier": "seven_days", "filename": filename} for filename in created
                ],
            ),
            {"trigger": "periodic_scan"},
        )
        self.assertEqual(store.load_important_view_sources(), set(created))
        selected = store.select_tier_for_prompt("seven_days", max_files=10)
        self.assertEqual(set(selected.selected_ids), set(created))

        store.upsert_candidates(
            [{"action": "revise", "memory_ref": f"seven_days:{created[1]}", "content": "项目必须兼容 Windows 和 Linux。",
              "expected_content_hash": sha256("项目必须兼容 Linux。".encode()).hexdigest()}],
        )

        self.assertFalse(store.important_view_is_current())
        self.assertEqual(store.load_important_view_sources(), set())
        refreshed = store.select_tier_for_prompt("seven_days", max_files=10)
        self.assertEqual(set(refreshed.selected_ids), set(created))

    def test_legacy_destructive_outputs_cannot_change_fragments_or_view(self) -> None:
        store = self._store()
        store.create_fragment("permanent", "偏好.md", "用户偏好简洁回复。")
        store.create_fragment("seven_days", "副本.md", "用户偏好简洁回复。")
        execute(_Context(self.root, "原热画像", featured=[{"tier": "seven_days", "filename": "副本.md"}]),
                {"trigger": "periodic_scan"})
        from run.memory.store import connection
        with connection(self.root, "alice", write=True) as db:
            db.execute("INSERT INTO memory_source_state SELECT id FROM memory_fragments WHERE tier='seven_days'")
        for action in ("drop_duplicate", "merge_permanent"):
            with self.subTest(action=action), self.assertRaisesRegex(AgentOutputError, "只允许更新视图"):
                execute(_Context(self.root, "不应发布", extra={"permanent_reconciliations": [{
                    "action": action, "tier": "seven_days", "filename": "副本.md",
                    "permanent_filename": "偏好.md", "content": "不应写入",
                }]}), {"trigger": "periodic_scan"})
        self.assertEqual(require_present(store.get_entry("permanent", "偏好.md"))["content"], "用户偏好简洁回复。")
        self.assertEqual(self.path.read_text("utf-8").strip(), "原热画像")
        self.assertEqual(store.load_important_view_sources(), frozenset({"副本.md"}))
        with connection(self.root, "alice") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_source_state").fetchone()[0], 1)

    def test_expired_featured_reference_rolls_back_the_file_and_source_metadata(self) -> None:
        from datetime import timedelta
        from run.memory import utc_now

        store = self._store()
        store.create_fragment("seven_days", "old.md", "old", now=utc_now() - timedelta(days=9))
        store.create_fragment("seven_days", "current.md", "current")
        store.set_important_view_sources(["current.md"])
        self.path.write_text("previous", "utf-8")
        context = _Context(self.root, "invalid", featured=[{"tier": "seven_days", "filename": "old.md"}])
        with self.assertRaisesRegex(AgentOutputError, "到期"):
            execute(context, {"trigger": "periodic_scan"})
        self.assertEqual(self.path.read_text("utf-8"), "previous")
        self.assertEqual(store.load_important_view_sources(), {"current.md"})

    def test_forgetting_during_generation_rejects_late_output(self) -> None:
        store = self._store()
        store.create_fragment("seven_days", "source.md", "private")
        store.set_important_view_sources(["source.md"])
        self.path.write_text("previous", "utf-8")

        class ForgetDuringScan(_Context):
            def run_model(self, input_data):
                store.forget("source.md")
                return super().run_model(input_data)

        with self.assertRaisesRegex(AgentOutputError, "巡检期间记忆发生变化"):
            execute(ForgetDuringScan(self.root, "private"), {"trigger": "periodic_scan"})
        self.assertEqual(self.path.read_text("utf-8"), "previous")
        self.assertFalse(store.important_view(enabled=True, budget=20000)[2])

    def test_invalid_or_sensitive_output_is_rejected(self) -> None:
        with self.assertRaisesRegex(AgentOutputError, "content 字符串"):
            execute(_Context(self.root, None), {"trigger": "periodic_scan"})
        with self.assertRaisesRegex(AgentOutputError, "敏感凭据"):
            execute(
                _Context(self.root, "token=abcdef12345"),
                {"trigger": "periodic_scan"},
            )


if __name__ == "__main__":
    unittest.main()
