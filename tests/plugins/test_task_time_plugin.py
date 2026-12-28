from __future__ import annotations

from tests.type_assertions import require_present

import tempfile
import unittest
from typing import Any, cast
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from agents.time_plan.executor import execute as plan_time
from plugins.manifest import parse_plugin_manifest
from plugins.task_time.tool import run
from run.agents import AgentOutputError
from run.infra import LogStore
from run.scheduler import CronStore, CronValidationError, normalize_task
from run.tools import discover_tools, resolve_tool_timeout


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class TaskTimePluginOptimizationTests(unittest.TestCase):
    @staticmethod
    def context(root: Path, user: str = "alice") -> dict[str, str]:
        return {"root": str(root), "user": user, "source": "test"}

    @staticmethod
    def create_task(
        root: Path,
        title: str,
        *,
        status: str = "enabled",
    ) -> dict:
        context = TaskTimePluginOptimizationTests.context(root)
        result = run(
            "create",
            title=title,
            prompt=f"执行任务：{title}",
            type="recurring",
            interval_seconds=300,
            context=context,
        )
        if status != "enabled":
            return run(
                "update",
                task_id=result["task"]["task_id"],
                status=status,
                context=context,
            )["task"]
        return result["task"]

    def test_list_query_filters_title_case_insensitively_and_recounts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.create_task(root, "Daily Backup")
            self.create_task(root, "DATABASE BACKUP", status="paused")
            self.create_task(root, "Weekly report")
            context = self.context(root)

            filtered = run("list", query="  backup  ", context=context)
            self.assertEqual(filtered["total"], 2)
            self.assertEqual(filtered["active"], 1)
            self.assertEqual(
                {task["title"] for task in filtered["tasks"]},
                {"Daily Backup", "DATABASE BACKUP"},
            )
            all_tasks = run("list", query="   ", context=context)
            self.assertEqual(all_tasks["total"], 3)
            self.assertEqual(all_tasks["active"], 2)
            self.assertEqual(run("list", query="不存在", context=context)["tasks"], [])

    def test_get_reads_one_task_without_using_list_and_reports_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = self.create_task(root, "Direct lookup")
            context = self.context(root)
            with patch.object(CronStore, "list_tasks", side_effect=AssertionError("get 不应遍历任务")):
                fetched = run("get", task_id=task["task_id"], context=context)
            self.assertTrue(fetched["ok"])
            self.assertEqual(fetched["task"], task)

            missing = run("get", task_id="cron_deadbeef", context=context)
            self.assertEqual(
                missing,
                {"ok": False, "error": "任务不存在: cron_deadbeef"},
            )
            with self.assertRaisesRegex(ValueError, "get 需要 task_id"):
                run("get", context=context)

    def test_existing_create_update_delete_behavior_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self.context(root)
            created = run(
                "create",
                title="heartbeat",
                prompt="独立执行一次健康检查并汇报结果。",
                type="daily",
                time="09:30",
                context=context,
            )
            self.assertTrue(created["ok"])
            task_id = created["task"]["task_id"]
            updated = run("update", task_id=task_id, title="heartbeat v2", context=context)
            self.assertEqual(updated["task"]["time"], "09:30")
            self.assertEqual(updated["task"]["type"], "daily")
            self.assertTrue(run("delete", task_id=task_id, context=context)["deleted"])
            self.assertFalse(run("get", task_id=task_id, context=context)["ok"])

    def test_weekly_range_count_and_execution_history(self) -> None:
        from cron import schedule as cron_schedule

        fixed = datetime.fromisoformat("2026-12-28T08:00:00+08:00")
        original_as_beijing = cron_schedule._as_beijing

        def fixed_as_beijing(value=None):
            return fixed if value is None else original_as_beijing(value)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self.context(root)
            with (
                patch("run.scheduler.cron_store.now_beijing", return_value=fixed.isoformat()),
                patch.object(cron_schedule, "_as_beijing", side_effect=fixed_as_beijing),
            ):
                created = run(
                    "create", title="weekly", prompt="检查状态", type="weekly",
                    weekdays=[1, 5], times=["09:00", "20:00"],
                    start_date="2026-10-01", end_date="2026-12-31", max_runs=3,
                    context=context,
                )["task"]
            self.assertEqual(created["weekdays"], [1, 5])
            self.assertEqual(created["times"], ["09:00", "20:00"])
            self.assertEqual(created["max_runs"], 3)
            LogStore(root).append_cron({
                "executed_at": "2026-10-02T09:00:00+08:00", "user": "alice",
                "task_id": created["task_id"], "status": "failed", "duration_ms": 10,
                "result": {}, "error": {"type": "RuntimeError", "message": "boom"},
            })
            with patch.object(LogStore, "list_cron", side_effect=AssertionError("history 不应扫描用户全部记录")):
                history = run("history", task_id=created["task_id"], history_limit=5, context=context)
            self.assertEqual(history["runs"][0]["status"], "failed")
            self.assertEqual(history["runs"][0]["error"]["message"], "boom")

            with (
                patch("run.scheduler.cron_store.now_beijing", return_value=fixed.isoformat()),
                patch.object(cron_schedule, "_as_beijing", side_effect=fixed_as_beijing),
            ):
                updated = run(
                    "update",
                    task_id=created["task_id"],
                    time="12:30",
                    start_date="",
                    end_date="",
                    clear_max_runs=True,
                    context=context,
                )["task"]
            self.assertEqual(updated["time"], "12:30")
            self.assertNotIn("times", updated)
            self.assertNotIn("start_date", updated)
            self.assertNotIn("end_date", updated)
            self.assertNotIn("max_runs", updated)

    def test_create_update_and_clear_task_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self.context(root)
            created = run("create", title="timeout", prompt="x", type="daily", time="09:00", timeout=120, context=context)["task"]
            task_id = created["task_id"]
            self.assertEqual(created["timeout"], 120)
            unchanged = run("update", task_id=task_id, title="renamed", context=context)["task"]
            self.assertEqual(unchanged["timeout"], 120)
            updated = run("update", task_id=task_id, no_timeout=True, context=context)["task"]
            self.assertTrue(updated["no_timeout"])
            self.assertNotIn("timeout", updated)
            cleared = run("update", task_id=task_id, clear_timeout=True, context=context)["task"]
            self.assertNotIn("timeout", cleared)
            self.assertNotIn("no_timeout", cleared)
            for change in ({"timeout": 5, "no_timeout": True}, {"no_timeout": True, "clear_timeout": True}):
                with self.subTest(change=change), self.assertRaisesRegex(CronValidationError, "不能同时"):
                    run("update", task_id=task_id, context=context, **cast(Any, change))
            with self.assertRaises(CronValidationError):
                run("create", title="bad", prompt="x", type="daily", time="09:00", timeout=0, context=context)

    def test_task_execution_timeout_does_not_change_tool_write_timeout(self) -> None:
        definition = require_present(discover_tools(PROJECT_ROOT, "alice").get("task_time"))
        for seconds in (1, 86400):
            with self.subTest(seconds=seconds):
                self.assertEqual(resolve_tool_timeout(
                    definition, {"action": "create", "timeout": seconds}, default_timeout=240,
                ), 240)

    def test_time_plan_can_reschedule_timed_out_once_but_ordinary_edits_do_not_restart_it(self) -> None:
        request = "改到明天同一时间重新执行"
        now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
        tomorrow = (now + timedelta(days=1)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self.context(root)
            store = CronStore(root, "alice")
            task = store.create(normalize_task(
                title="一次性任务", prompt="生成报告", user="alice", type="once", timeout=90,
                status="timed_out", last_stop_reason="timeout",
            ))
            task_id = task["task_id"]
            input_data = {"action": "edit", "user_request": request, "edit_request": request,
                          "current_time_beijing": now.isoformat(), "existing_task": task}
            draft = {"action": "edit", "type": "once", "prompt": task["prompt"]}
            unchanged = plan_time(SimpleNamespace(run_model=lambda _: SimpleNamespace(data=draft)), input_data)
            only_content = {key: value for key, value in unchanged.data.items() if key != "action"}
            self.assertEqual(run("update", task_id=task_id, context=context, **only_content)["task"]["status"], "timed_out")
            bad = {**draft, "status": "enabled"}
            with self.assertRaises(AgentOutputError):
                plan_time(SimpleNamespace(run_model=lambda _: SimpleNamespace(data=bad)), input_data)
            with self.assertRaisesRegex(CronValidationError, "未来"):
                run("update", task_id=task_id, context=context, status="enabled",
                    next_run_at=(now - timedelta(days=1)).isoformat())
            self.assertEqual(store.read(task_id)["status"], "timed_out")
            draft.update(status="enabled", next_run_at=tomorrow)
            result = plan_time(SimpleNamespace(run_model=lambda _: SimpleNamespace(data=draft)), input_data)
            fields = {key: value for key, value in result.data.items() if key != "action"}
            self.assertTrue(run("update", task_id=task_id, context=context, **fields)["ok"])
            saved = store.read(task_id)
            self.assertEqual((saved["status"], saved["next_run_at"]), ("enabled", tomorrow))
            self.assertEqual((saved["timeout"], saved["last_stop_reason"], saved["successful_runs"]), (90, "timeout", 0))
            with self.assertRaises(AgentOutputError):
                plan_time(SimpleNamespace(run_model=lambda _: result),
                          {**input_data, "existing_task": {**task, "status": "paused"}})

    def test_context_query_and_action_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "root 或 user"):
                run("list", context={})
            with self.assertRaisesRegex(ValueError, "非法用户名称"):
                run("list", context=self.context(root, "../escape"))
            with self.assertRaisesRegex(ValueError, "query 必须是字符串"):
                run("list", query=None, context=self.context(root))  # type: ignore[arg-type]
            with self.assertRaisesRegex(ValueError, "list / get"):
                run("unknown", context=self.context(root))

    def test_time_plan_and_tool_share_retry_policy_without_moving_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self.context(root)
            task = self.create_task(root, "Retry policy")
            request = "失败后最多重试三次，首次等一分钟"
            input_data = {"action": "edit", "user_request": request, "edit_request": request,
                          "current_time_beijing": task["created_at"], "existing_task": task}
            draft = {"action": "edit", "type": "recurring", "interval_seconds": 300, "prompt": task["prompt"],
                     "retry_max_retries": 3, "retry_initial_seconds": 60}
            result = plan_time(SimpleNamespace(run_model=lambda _: SimpleNamespace(data=draft)), input_data)
            fields = {key: value for key, value in result.data.items() if key != "action"}
            updated = run("update", task_id=task["task_id"], context=context, **fields)
            saved = updated["task"]
            self.assertIn("可能重复发信", updated["warning"])
            self.assertEqual((saved["retry_max_retries"], saved["retry_initial_seconds"],
                              saved["retry_max_seconds"], saved["retry_on_timeout"]), (3, 60, 900, False))
            self.assertEqual(saved["next_run_at"], task["next_run_at"])
            invalid_policies: tuple[dict[str, Any], ...] = (
                {"retry_on_timeout": 1}, {"retry_max_retries": True}, {"retry_max_seconds": 59},
            )
            for bad in invalid_policies:
                with self.subTest(bad=bad):
                    rejected = SimpleNamespace(run_model=lambda _: SimpleNamespace(data={**draft, **bad}))
                    with self.assertRaises(AgentOutputError):
                        plan_time(rejected, input_data)
                    with self.assertRaises(CronValidationError):
                        run("update", task_id=task["task_id"], context=context, **bad)
            self.assertEqual(run("get", task_id=task["task_id"], context=context)["task"], saved)

    def test_manifest_and_instruction_contract_are_updated(self) -> None:
        manifest = parse_plugin_manifest(
            PROJECT_ROOT / "plugins" / "task_time" / "SKILL.md",
            root=PROJECT_ROOT,
        )
        tools = {item["name"]: item["input_schema"] for item in manifest.tools}
        schema = tools["schedule_create"]
        self.assertEqual(manifest.tool["version"], "2.3.0")
        self.assertEqual(
            set(tools),
            {"schedule_list", "schedule_get", "schedule_history",
             "schedule_create", "schedule_update", "schedule_delete"},
        )
        self.assertEqual(schema["properties"]["interval_seconds"]["minimum"], 60)
        self.assertIn("weekly", schema["properties"]["type"]["enum"])
        self.assertIn("monthly", schema["properties"]["type"]["enum"])
        self.assertIn("query", tools["schedule_list"]["properties"])
        self.assertIn("retry", schema["properties"])
        self.assertNotIn("action", schema["properties"])

        skill_text = (PROJECT_ROOT / "plugins" / "task_time" / "SKILL.md").read_text("utf-8")
        trigger_text = (PROJECT_ROOT / "agents" / "time_plan" / "trigger.md").read_text("utf-8")
        agents_text = (PROJECT_ROOT / "agents.md").read_text("utf-8")
        self.assertIn("自然语言定时需求必须先经 `time_plan` 子代理解析", skill_text)
        self.assertIn("主智能体硬性调用规则", trigger_text)
        self.assertIn("schedule_get", trigger_text)
        self.assertIn("不得直接猜测时间参数", agents_text)


if __name__ == "__main__":
    unittest.main()
