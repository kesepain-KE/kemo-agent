from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plugins.manifest import parse_plugin_manifest
from plugins.task_plan.tool import run
from run.tasks import execute_plan
from run.tasks import PlanStore, normalize_plan
from run.tools import discover_tools, validate_arguments


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class TaskPlanPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "users" / "alice").mkdir(parents=True)
        (self.root / "config").mkdir()
        (self.root / "config" / "global_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": False}}),
            "utf-8",
        )
        self.context = {
            "root": str(self.root),
            "user": "alice",
            "source": "test",
            "session_id": "session-a",
        }

    def create_plan(
        self,
        *,
        steps: int = 2,
        status: str = "pending",
        auto_accept: bool = False,
        source: str = "test",
        session_id: str = "session-a",
    ) -> dict:
        plan = normalize_plan(
            title="测试计划",
            description="验证运行态插件",
            user="alice",
            source=source,
            session_id=session_id,
            status=status,
            auto_accept=auto_accept,
            steps=[
                {
                    "step_id": f"step_{index}",
                    "title": f"步骤 {index}",
                    "description": f"执行步骤 {index}",
                    "tool_name": None,
                    "tool_arguments": {},
                    "critical": True,
                }
                for index in range(1, steps + 1)
            ],
        )
        return PlanStore(self.root, "alice").create(plan)

    def test_manifest_is_discovered_with_correction_actions(self) -> None:
        manifest = parse_plugin_manifest(
            PROJECT_ROOT / "plugins" / "task_plan" / "SKILL.md",
            root=PROJECT_ROOT,
        )
        self.assertEqual(manifest.tool["name"], "task_plan")
        self.assertEqual(manifest.tool["version"], "1.2.0")
        tools = {item["name"]: item["input_schema"] for item in manifest.tools}
        self.assertEqual(
            set(tools),
            {
                "plan_view", "plan_list", "plan_edit", "plan_revise_remaining",
                "plan_step_done", "plan_step_fail", "plan_step_retry",
                "plan_step_reset", "plan_step_skip", "plan_abort",
                "plan_approve", "plan_pause", "plan_resume",
            },
        )
        for schema in tools.values():
            self.assertNotIn("action", schema["properties"])
        validate_arguments(tools["plan_list"], {})
        validate_arguments(tools["plan_edit"], {"plan_id": "plan_12345678", "revision": 1})

    def test_list_view_and_active_plan_fallback(self) -> None:
        plan = self.create_plan()
        listed = run(action="list", context=self.context)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["plans"][0]["plan_id"], plan["plan_id"])
        viewed = run(action="view", context=self.context)
        self.assertTrue(viewed["ok"])
        self.assertEqual(viewed["plan"]["plan_id"], plan["plan_id"])

    def test_active_plan_fallback_does_not_cross_conversation_spaces(self) -> None:
        plan_a = self.create_plan(
            source="web",
            session_id="conversation-a",
        )
        context_b = {
            **self.context,
            "source": "web",
            "session_id": "conversation-b",
        }

        viewed = run(action="view", context=context_b)
        aborted = run(action="abort", context=context_b)
        explicit_view = run(
            action="view",
            plan_id=plan_a["plan_id"],
            context=context_b,
        )
        explicit_abort = run(
            action="abort",
            plan_id=plan_a["plan_id"],
            context=context_b,
        )

        self.assertFalse(viewed["ok"])
        self.assertIn("没有活跃计划", viewed["error"])
        self.assertFalse(aborted["ok"])
        self.assertIn("没有活跃计划", aborted["error"])
        self.assertFalse(explicit_view["ok"])
        self.assertIn("其他对话空间", explicit_view["error"])
        self.assertFalse(explicit_abort["ok"])
        self.assertIn("其他对话空间", explicit_abort["error"])
        self.assertEqual(
            PlanStore(self.root, "alice").read(plan_a["plan_id"])["status"],
            "pending",
        )

    def test_list_only_returns_current_conversation_space(self) -> None:
        plan_a = self.create_plan(
            source="web",
            session_id="conversation-a",
        )
        self.create_plan(
            source="web",
            session_id="conversation-b",
        )

        listed = run(
            action="list",
            context={
                **self.context,
                "source": "web",
                "session_id": "conversation-a",
            },
        )

        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["plans"][0]["plan_id"], plan_a["plan_id"])

    def test_list_fails_closed_without_conversation_identity(self) -> None:
        result = run(
            action="list",
            context={"root": str(self.root), "user": "alice"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("source", result["error"])

    def test_step_done_does_not_overwrite_a_concurrent_completion(self) -> None:
        plan = self.create_plan(status="approved")
        delegate = PlanStore(self.root, "alice")

        class RacingStore:
            def __init__(self) -> None:
                self.read_count = 0

            def read(self, plan_id: str) -> dict:
                value = delegate.read(plan_id)
                self.read_count += 1
                if self.read_count == 2:
                    delegate.update(
                        plan_id,
                        lambda current: {
                            **current,
                            "status": "running",
                            "current_step": "step_1",
                            "steps": [
                                {
                                    **step,
                                    "status": "completed",
                                    "result": "另一个执行器的结果",
                                    "finished_at": "external",
                                }
                                if step.get("step_id") == "step_1"
                                else step
                                for step in current["steps"]
                            ],
                        },
                    )
                return value

            def update(self, *args, **kwargs):
                return delegate.update(*args, **kwargs)

        racing = RacingStore()
        with patch("plugins.task_plan.tool.PlanStore", return_value=racing):
            result = run(
                action="step_done",
                plan_id=plan["plan_id"],
                step_id="step_1",
                result="陈旧执行器的结果",
                context=self.context,
            )

        self.assertTrue(result["ok"])
        current = delegate.read(plan["plan_id"])
        self.assertEqual(current["steps"][0]["status"], "completed")
        self.assertEqual(current["steps"][0]["result"], "另一个执行器的结果")

    def test_step_fail_does_not_overwrite_a_concurrent_completion(self) -> None:
        plan = self.create_plan(status="approved")
        delegate = PlanStore(self.root, "alice")

        class RacingStore:
            def __init__(self) -> None:
                self.read_count = 0

            def read(self, plan_id: str) -> dict:
                value = delegate.read(plan_id)
                self.read_count += 1
                if self.read_count == 2:
                    delegate.update(
                        plan_id,
                        lambda current: {
                            **current,
                            "status": "running",
                            "current_step": "step_1",
                            "steps": [
                                {
                                    **step,
                                    "status": "completed",
                                    "result": "已完成",
                                    "finished_at": "external",
                                }
                                if step.get("step_id") == "step_1"
                                else step
                                for step in current["steps"]
                            ],
                        },
                    )
                return value

            def update(self, *args, **kwargs):
                return delegate.update(*args, **kwargs)

        racing = RacingStore()
        with patch("plugins.task_plan.tool.PlanStore", return_value=racing):
            result = run(
                action="step_fail",
                plan_id=plan["plan_id"],
                step_id="step_1",
                error="陈旧执行器的错误",
                context=self.context,
            )

        self.assertFalse(result["ok"])
        current = delegate.read(plan["plan_id"])
        self.assertEqual(current["steps"][0]["status"], "completed")
        self.assertEqual(current["steps"][0]["result"], "已完成")

    def test_all_plan_actions_fail_closed_without_complete_scope(self) -> None:
        plan = self.create_plan()
        for action in (
            "view",
            "abort",
            "approve",
            "pause",
            "resume",
            "edit",
            "retry_step",
            "reset_step",
            "step_done",
            "step_fail",
        ):
            with self.subTest(action=action):
                result = run(
                    action=action,
                    plan_id=plan["plan_id"],
                    step_id="step_1",
                    revision=plan["revision"],
                    title="should not apply",
                    result="should not apply",
                    error="should not apply",
                    context={"root": str(self.root), "user": "alice"},
                )
                self.assertFalse(result["ok"])
                self.assertIn("source", result["error"])

        self.assertEqual(
            PlanStore(self.root, "alice").read(plan["plan_id"])["status"],
            "pending",
        )

    def test_step_done_persists_result_is_idempotent_and_auto_completes(self) -> None:
        plan = self.create_plan(status="approved")
        first = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_1",
            result="第一步已完成",
            context=self.context,
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["plan"]["status"], "running")
        self.assertEqual(first["plan"]["steps"][0]["result"], "第一步已完成")
        self.assertEqual(first["completed_step"]["step_id"], "step_1")
        self.assertEqual(first["progress"], {"completed": 1, "total": 2, "remaining": 1})
        self.assertEqual(first["next_step"]["step_id"], "step_2")
        self.assertEqual(
            [step["step_id"] for step in first["remaining_steps"]],
            ["step_2"],
        )
        self.assertEqual(first["plan_status"], "running")
        revision = first["plan"]["revision"]
        repeated = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_1",
            result="网络重试不应覆盖",
            context=self.context,
        )
        self.assertEqual(repeated["plan"]["revision"], revision)
        self.assertEqual(repeated["plan"]["steps"][0]["result"], "第一步已完成")

        completed = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_2",
            result="第二步已完成",
            context=self.context,
        )
        self.assertTrue(completed["ok"])
        self.assertEqual(completed["plan"]["status"], "completed")
        self.assertEqual(completed["progress"], {"completed": 2, "total": 2, "remaining": 0})
        self.assertIsNone(completed["next_step"])
        self.assertEqual(completed["remaining_steps"], [])
        self.assertEqual(completed["plan_status"], "completed")
        self.assertTrue(
            all(step["status"] == "completed" for step in completed["plan"]["steps"])
        )

    def test_agent_managed_inflight_step_can_finish_after_pause_without_resuming(self) -> None:
        from run.tasks.execution_lease import new_owner
        plan = self.create_plan(status="approved")
        store = PlanStore(self.root, "alice")
        owner = new_owner("agent_managed", "run_owner")

        def claim(p, slot):
            slot.claim(p, owner)
            p["status"] = "running"

        store.update(plan["plan_id"], transition=claim)
        store.update(plan["plan_id"], lambda current: {**current, "status": "paused"})

        rejected = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_1",
            result="普通调用不应修改暂停计划",
            context=self.context,
        )
        self.assertFalse(rejected["ok"])

        completed = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_1",
            result="当前步骤在暂停后收尾完成",
            context={
                **self.context,
                "task_plan_mode": "agent_managed",
                "run_id": "run_owner",
                "task_plan_id": plan["plan_id"],
            },
        )
        self.assertTrue(completed["ok"])
        self.assertEqual(completed["plan"]["status"], "paused")
        self.assertEqual(completed["completed_step"]["status"], "completed")
        self.assertIsNone(completed["next_step"])
        self.assertEqual(completed["progress"]["remaining"], 1)

    def test_executor_managed_mode_rejects_agent_step_state_writes(self) -> None:
        plan = self.create_plan(status="running")
        result = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_1",
            context={**self.context, "task_plan_mode": "executor_managed"},
        )
        self.assertFalse(result["ok"])
        self.assertIn("框架执行器维护状态", result["error"])
        self.assertEqual(
            PlanStore(self.root, "alice").read(plan["plan_id"])["steps"][0]["status"],
            "pending",
        )

    def test_step_fail_stores_schema_error_and_pauses(self) -> None:
        plan = self.create_plan(status="running")
        failed = run(
            action="step_fail",
            plan_id=plan["plan_id"],
            step_id="step_1",
            error="外部服务不可用",
            context=self.context,
        )
        self.assertTrue(failed["ok"])
        self.assertEqual(failed["plan"]["status"], "paused")
        step = failed["plan"]["steps"][0]
        self.assertEqual(step["status"], "failed")
        self.assertEqual(step["error"]["message"], "外部服务不可用")
        self.assertEqual(step["error"]["exception_type"], "ManualStepFailure")

    def test_edit_uses_revision_and_preserves_completed_steps(self) -> None:
        plan = self.create_plan(status="paused")
        store = PlanStore(self.root, "alice")
        plan = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "steps": [
                    {**current["steps"][0], "status": "completed", "result": "done"},
                    current["steps"][1],
                ],
            },
        )
        edited = run(
            action="edit",
            plan_id=plan["plan_id"],
            revision=plan["revision"],
            title="修正后的计划",
            steps=[{
                "step_id": "step_2",
                "tool_name": "shell",
                "tool_arguments": {"command": "pwd"},
                "depends_on": ["step_1"],
                "critical": False,
            }],
            context=self.context,
        )
        self.assertTrue(edited["ok"])
        self.assertFalse(edited["activated"])
        self.assertEqual(edited["reason"], "activation_disabled")
        self.assertEqual(edited["plan"]["status"], "paused")
        self.assertEqual(edited["plan"]["revision"], plan["revision"] + 1)
        self.assertEqual(edited["plan"]["title"], "修正后的计划")
        self.assertEqual(edited["plan"]["steps"][0]["result"], "done")
        self.assertEqual(edited["plan"]["steps"][1]["tool_name"], "shell")
        stale = run(
            action="edit",
            plan_id=plan["plan_id"],
            revision=plan["revision"],
            description="陈旧修改",
            context=self.context,
        )
        self.assertFalse(stale["ok"])
        self.assertIn("版本已变化", stale["error"])
        completed = run(
            action="edit",
            plan_id=plan["plan_id"],
            revision=edited["plan"]["revision"],
            steps=[{"step_id": "step_1", "critical": False}],
            context=self.context,
        )
        self.assertFalse(completed["ok"])
        self.assertIn("已完成步骤", completed["error"])

    def test_edit_reactivates_failed_plan_when_policy_is_enabled(self) -> None:
        (self.root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": True}}),
            "utf-8",
        )
        plan = self.create_plan(status="failed")
        edited = run(
            action="edit",
            plan_id=plan["plan_id"],
            revision=plan["revision"],
            description="已经修正失败原因",
            context=self.context,
        )
        self.assertTrue(edited["ok"])
        self.assertTrue(edited["activated"])
        self.assertEqual(edited["reason"], "auto_retry_on_fix")
        self.assertEqual(edited["plan"]["status"], "approved")

    def test_revise_remaining_reorders_and_physically_deletes_pending_steps(self) -> None:
        plan = self.create_plan(steps=6, status="running")
        store = PlanStore(self.root, "alice")
        progressed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "current_step": "step_3",
                "steps": [
                    {
                        **step,
                        "status": "completed" if step["step_id"] in {"step_1", "step_2", "step_3"} else "pending",
                        "result": "done" if step["step_id"] in {"step_1", "step_2", "step_3"} else None,
                    }
                    for step in current["steps"]
                ],
            },
        )

        revised = run(
            action="revise_remaining",
            plan_id=plan["plan_id"],
            revision=progressed["revision"],
            steps=[
                {"step_id": "step_5", "position": 1, "depends_on": []},
                {"step_id": "step_4", "position": 2, "depends_on": []},
            ],
            context=self.context,
        )

        self.assertTrue(revised["ok"], revised)
        self.assertEqual(
            [step["step_id"] for step in revised["plan"]["steps"]],
            ["step_1", "step_2", "step_3", "step_5", "step_4"],
        )
        self.assertEqual(revised["next_step"]["step_id"], "step_5")
        self.assertEqual(revised["plan"]["status"], "running")
        self.assertEqual(revised["plan"]["revision"], progressed["revision"] + 1)
        self.assertNotIn("step_6", revised["plan"]["steps"])

    def test_revise_remaining_resumes_paused_plan_without_auto_retry_config(self) -> None:
        plan = self.create_plan(status="paused", auto_accept=False)
        store = PlanStore(self.root, "alice")
        progressed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "steps": [
                    {**current["steps"][0], "status": "completed", "result": "done"},
                    current["steps"][1],
                ],
            },
        )

        revised = run(
            action="revise_remaining",
            plan_id=plan["plan_id"],
            revision=progressed["revision"],
            steps=[
                {"step_id": "step_2", "position": 1, "depends_on": ["step_1"]},
            ],
            context=self.context,
        )

        self.assertTrue(revised["ok"], revised)
        self.assertEqual(revised["plan"]["status"], "approved")
        self.assertTrue(revised["activated"])
        self.assertEqual(revised["remaining_steps"][0]["step_id"], "step_2")
        self.assertEqual(revised["plan"]["steps"][0]["status"], "completed")

    def test_revise_remaining_returns_stable_conflict_code(self) -> None:
        plan = self.create_plan(status="running")
        store = PlanStore(self.root, "alice")
        latest = store.update(plan["plan_id"], lambda current: {**current, "title": "new"})

        rejected = run(
            action="revise_remaining",
            plan_id=plan["plan_id"],
            revision=plan["revision"],
            steps=[{"step_id": "step_2", "position": 1, "depends_on": []}],
            context=self.context,
        )

        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error_code"], "plan_revision_conflict")
        self.assertEqual(store.read(plan["plan_id"]), latest)

    def test_revise_remaining_rejects_cycles_without_mutating_plan(self) -> None:
        plan = self.create_plan(steps=3, status="running")
        store = PlanStore(self.root, "alice")
        progressed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "steps": [
                    {
                        **step,
                        "status": "completed" if step["step_id"] == "step_1" else "pending",
                        "result": "done" if step["step_id"] == "step_1" else None,
                    }
                    for step in current["steps"]
                ],
            },
        )

        rejected = run(
            action="revise_remaining",
            plan_id=plan["plan_id"],
            revision=progressed["revision"],
            steps=[
                {"step_id": "step_2", "position": 1, "depends_on": ["step_3"]},
                {"step_id": "step_3", "position": 2, "depends_on": ["step_2"]},
            ],
            context=self.context,
        )

        self.assertFalse(rejected["ok"])
        self.assertIn("循环依赖", rejected["error"])
        current = store.read(plan["plan_id"])
        self.assertEqual(current["revision"], progressed["revision"])
        self.assertEqual([step["step_id"] for step in current["steps"]], ["step_1", "step_2", "step_3"])

    def test_revise_remaining_does_not_reset_failed_step_by_default(self) -> None:
        plan = self.create_plan(steps=3, status="running")
        store = PlanStore(self.root, "alice")
        failed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "status": "paused",
                "steps": [
                    {
                        **step,
                        "status": (
                            "failed" if step["step_id"] == "step_2"
                            else "completed" if step["step_id"] == "step_1"
                            else step["status"]
                        ),
                        "error": {"message": "failed"} if step["step_id"] == "step_2" else step["error"],
                        "result": "done" if step["step_id"] == "step_1" else step["result"],
                    }
                    for step in current["steps"]
                ],
            },
        )

        revised = run(
            action="revise_remaining",
            plan_id=plan["plan_id"],
            revision=failed["revision"],
            retry_failed=False,
            steps=[
                {"step_id": "step_2", "position": 1, "depends_on": []},
                {"step_id": "step_3", "position": 2, "depends_on": []},
            ],
            context=self.context,
        )

        self.assertTrue(revised["ok"], revised)
        self.assertEqual(revised["plan"]["steps"][1]["status"], "failed")
        self.assertEqual(revised["plan"]["status"], "paused")

    def test_skip_step_records_skipped_and_unblocks_the_next_branch(self) -> None:
        plan = self.create_plan(steps=3, status="running")
        store = PlanStore(self.root, "alice")
        progressed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "current_step": "step_1",
                "steps": [
                    {
                        **current["steps"][0],
                        "status": "completed",
                        "result": "done",
                    },
                    {
                        **current["steps"][1],
                        "critical": False,
                    },
                    {
                        **current["steps"][2],
                        "depends_on": ["step_2"],
                    },
                ],
            },
        )

        skipped = run(
            action="skip_step",
            plan_id=plan["plan_id"],
            step_id="step_2",
            revision=progressed["revision"],
            context=self.context,
        )

        self.assertTrue(skipped["ok"], skipped)
        self.assertEqual(skipped["plan"]["steps"][1]["status"], "skipped")
        self.assertEqual(skipped["next_step"]["step_id"], "step_3")

    def test_retry_step_defaults_to_reset_only_and_reset_step_never_activates(self) -> None:
        plan = self.create_plan(status="running")
        failed = run(
            action="step_fail",
            plan_id=plan["plan_id"],
            step_id="step_1",
            error="需要修正",
            context=self.context,
        )["plan"]
        retried = run(
            action="retry_step",
            plan_id=plan["plan_id"],
            step_id="step_1",
            revision=failed["revision"],
            context=self.context,
        )
        self.assertTrue(retried["ok"])
        self.assertFalse(retried["activated"])
        self.assertEqual(retried["reason"], "activation_disabled")
        self.assertEqual(retried["plan"]["status"], "paused")
        reset_step = retried["plan"]["steps"][0]
        self.assertEqual(reset_step["status"], "pending")
        self.assertIsNone(reset_step["error"])
        self.assertIsNone(reset_step["result"])
        self.assertEqual(reset_step["started_at"], "")
        self.assertEqual(reset_step["finished_at"], "")

    def test_retry_step_does_not_activate_while_another_failed_step_remains(self) -> None:
        (self.root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": True}}),
            "utf-8",
        )
        plan = self.create_plan(status="paused")
        store = PlanStore(self.root, "alice")
        failed = store.update(
            plan["plan_id"],
            lambda current: {
                **current,
                "steps": [
                    {
                        **current["steps"][0],
                        "status": "failed",
                        "error": {"message": "first"},
                    },
                    {
                        "step_id": "step_2",
                        "title": "Second",
                        "description": "Second failed step",
                        "status": "failed",
                        "depends_on": [],
                        "tool_name": None,
                        "tool_arguments": {},
                        "critical": True,
                        "result": None,
                        "error": {"message": "second"},
                        "started_at": "",
                        "finished_at": "",
                    },
                ],
            },
        )

        retried = run(
            action="retry_step",
            plan_id=plan["plan_id"],
            step_id="step_1",
            revision=failed["revision"],
            context=self.context,
        )

        self.assertTrue(retried["ok"])
        self.assertFalse(retried["activated"])
        self.assertEqual(retried["reason"], "fix_incomplete")
        self.assertEqual(retried["plan"]["status"], "paused")
        self.assertEqual(retried["plan"]["steps"][0]["status"], "pending")
        self.assertEqual(retried["plan"]["steps"][1]["status"], "failed")

        (self.root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": True}}),
            "utf-8",
        )
        reset_plan = self.create_plan(status="paused")
        failed_again = PlanStore(self.root, "alice").update(
            reset_plan["plan_id"],
            lambda current: {
                **current,
                "status": "paused",
                "steps": [
                    {**current["steps"][0], "status": "failed", "error": {"message": "again"}},
                    current["steps"][1],
                ],
            },
        )
        reset = run(
            action="reset_step",
            plan_id=reset_plan["plan_id"],
            step_id="step_1",
            revision=failed_again["revision"],
            context=self.context,
        )
        self.assertTrue(reset["ok"])
        self.assertFalse(reset["activated"])
        self.assertEqual(reset["reason"], "reset_only")
        self.assertEqual(reset["plan"]["status"], "paused")
        self.assertEqual(reset["plan"]["steps"][0]["status"], "pending")

    def test_retry_step_reactivates_for_config_auto_accept_and_failed_plan(self) -> None:
        (self.root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": True}}),
            "utf-8",
        )
        plan = self.create_plan(status="running")
        failed = run(
            action="step_fail",
            plan_id=plan["plan_id"],
            step_id="step_1",
            error="需要修正",
            context=self.context,
        )["plan"]
        failed = PlanStore(self.root, "alice").update(
            plan["plan_id"],
            lambda current: {**current, "status": "failed"},
        )
        retried = run(
            action="retry_step",
            plan_id=plan["plan_id"],
            step_id="step_1",
            revision=failed["revision"],
            context=self.context,
        )
        self.assertTrue(retried["activated"])
        self.assertEqual(retried["reason"], "auto_retry_on_fix")
        self.assertEqual(retried["plan"]["status"], "approved")

        events = list(execute_plan(
            root=self.root,
            user="alice",
            plan_id=plan["plan_id"],
            config={"tools": {"enabled": False}},
        ))
        terminal = next(event for event in events if event.type == "done")
        self.assertEqual(terminal.metadata["status"], "completed")
        self.assertNotEqual(terminal.metadata.get("reason"), "no_runnable_step")

        (self.root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": False}}),
            "utf-8",
        )
        auto_plan = self.create_plan(status="running", auto_accept=True)
        auto_failed = run(
            action="step_fail",
            plan_id=auto_plan["plan_id"],
            step_id="step_1",
            error="需要修正",
            context=self.context,
        )["plan"]
        auto_retried = run(
            action="retry_step",
            plan_id=auto_plan["plan_id"],
            step_id="step_1",
            revision=auto_failed["revision"],
            context=self.context,
        )
        self.assertTrue(auto_retried["activated"])
        self.assertEqual(auto_retried["reason"], "auto_accept")
        self.assertEqual(auto_retried["plan"]["status"], "approved")

    def test_executor_state_actions_and_abort_fallback(self) -> None:
        plan = self.create_plan()
        approved = run(action="approve", plan_id=plan["plan_id"], context=self.context)
        self.assertEqual(approved["plan"]["status"], "approved")
        paused = run(action="pause", plan_id=plan["plan_id"], context=self.context)
        self.assertEqual(paused["plan"]["status"], "paused")
        resumed = run(action="resume", plan_id=plan["plan_id"], context=self.context)
        self.assertEqual(resumed["plan"]["status"], "approved")
        aborted = run(action="abort", context=self.context)
        self.assertEqual(aborted["plan"]["status"], "cancelled")
        self.assertTrue(
            all(step["status"] == "cancelled" for step in aborted["plan"]["steps"])
        )

    def test_invalid_inputs_are_safe_and_do_not_mutate(self) -> None:
        plan = self.create_plan(status="running")
        revision = plan["revision"]
        missing_step = run(
            action="step_done",
            plan_id=plan["plan_id"],
            step_id="step_99",
            context=self.context,
        )
        self.assertFalse(missing_step["ok"])
        self.assertIn("步骤不存在", missing_step["error"])
        self.assertEqual(PlanStore(self.root, "alice").read(plan["plan_id"])["revision"], revision)
        self.assertFalse(
            run(
                action="view",
                plan_id="../../config/global_config",
                context=self.context,
            )["ok"]
        )
        self.assertFalse(run(action="unknown", context=self.context)["ok"])
        self.assertFalse(run(action="approve", context=self.context)["ok"])
        with self.assertRaisesRegex(ValueError, "root 或 user"):
            run(action="list", context={})
        with self.assertRaisesRegex(ValueError, "非法用户名称"):
            run(
                action="list",
                context={"root": str(self.root), "user": "../escape"},
            )

    def test_management_tool_cannot_be_a_plan_step(self) -> None:
        with self.assertRaisesRegex(Exception, "管理工具"):
            normalize_plan(
                title="递归计划",
                description="不允许",
                user="alice",
                steps=[
                    {
                        "step_id": "step_1",
                        "title": "管理",
                        "description": "错误使用管理工具",
                        "tool_name": "task_plan",
                        "tool_arguments": {"action": "list"},
                        "critical": True,
                    }
                ],
            )


if __name__ == "__main__":
    unittest.main()
