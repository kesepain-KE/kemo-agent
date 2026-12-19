from __future__ import annotations

from typing import Any

import yaml
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch
from zoneinfo import ZoneInfo

from cron.executor import cron_task_timeout, execute_cron_task
from cron.schedule import compute_next_run, is_due
from cron.scheduler import (
    CronScheduler,
    _append_system_execution,
    _system_result_summary,
    cleanup_old_system_tasks,
    ensure_expand_task,
    ensure_memory_maintenance_tasks,
    ensure_memory_promotion_task,
    ensure_perception_task,
    ensure_session_sweep_task,
)
from cron.service import CronGenerationError, edit_cron_task, generate_cron_task
from run.scheduler import CRON_RETRY_DEFAULTS, CronConflictError, CronError, CronStore, CronValidationError, normalize_task
from run.infra import LogStore


BEIJING = ZoneInfo("Asia/Shanghai")


class CronStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CronStore(self.root, "alice")

    def _task(self, **overrides):
        values = {
            "title": "heartbeat",
            "prompt": "ping",
            "user": "alice",
            "type": "recurring",
            "interval_seconds": 60,
            "next_run_at": "2026-07-20T10:00:00+08:00",
        }
        values.update(overrides)
        return normalize_task(**values)

    def test_flat_schema_create_read_update(self) -> None:
        created = self.store.create(self._task())
        self.assertEqual(
            set(created),
            {
                "task_id", "title", "prompt", "user", "type",
                "interval_seconds", "next_run_at", "latest_run_at",
                "status", "created_at", "exec_mode", "successful_runs",
                "schema_version", "retry_attempts", "retry_at", *CRON_RETRY_DEFAULTS,
            },
        )
        self.assertTrue(created["created_at"].endswith("+08:00"))
        self.assertEqual(created["exec_mode"], "agent")
        self.assertNotIn("system_key", created)
        updated = self.store.update(
            created["task_id"],
            lambda task: {**task, "title": "renamed"},
        )
        self.assertEqual(updated["title"], "renamed")
        self.assertEqual(self.store.read(created["task_id"]), updated)

    def test_task_timeout_round_trip_and_validation(self) -> None:
        created = self.store.create(self._task(timeout=90))
        self.assertEqual(self.store.read(created["task_id"])["timeout"], 90)
        unlimited = self.store.create(self._task(no_timeout=True))
        self.assertTrue(self.store.read(unlimited["task_id"])["no_timeout"])
        self.assertNotIn("timeout", unlimited)
        for values in ({"timeout": 0}, {"timeout": 86401}, {"timeout": True},
                       {"timeout": 60, "no_timeout": True}, {"no_timeout": "false"}):
            with self.subTest(values=values), self.assertRaises(CronValidationError):
                self.store.create(self._task(**values))

    def test_timed_out_once_can_have_empty_next_run(self) -> None:
        task = normalize_task(title="once", prompt="x", user="alice", type="once", status="timed_out")
        self.assertEqual(task["next_run_at"], "")
        self.assertEqual(self.store.create(task)["status"], "timed_out")

    def test_type_specific_fields_are_enforced(self) -> None:
        with self.assertRaises(CronValidationError):
            self._task(interval_seconds=0)
        with self.assertRaisesRegex(CronValidationError, "once 任务需要 next_run_at"):
            normalize_task(
                title="once", prompt="x", user="alice", type="once",
            )
        completed_once = normalize_task(
            title="once", prompt="x", user="alice", type="once",
            status="completed",
        )
        self.assertEqual(completed_once["next_run_at"], "")
        with self.assertRaises(CronValidationError):
            normalize_task(
                title="daily", prompt="x", user="alice", type="daily",
                time="25:00", next_run_at="2026-07-20T10:00:00+08:00",
            )
        with self.assertRaises(CronValidationError):
            normalize_task(
                title="once", prompt="x", user="alice", type="once",
                next_run_at="not-a-time",
            )
        with self.assertRaises(CronValidationError):
            self._task(exec_mode="worker")

    def test_old_schema_is_migrated_and_persisted(self) -> None:
        directory = self.root / "users" / "alice" / "task_cron"
        directory.mkdir(parents=True)
        path = directory / "cron_1234abcd.json"
        path.write_text(
            json.dumps({
                "schema_version": 1,
                "task_id": "cron_1234abcd",
                "title": "legacy",
                "prompt": "run",
                "user": "alice",
                "source": "cli",
                "session_id": "old",
                "exec_mode": "agent",
                "system_key": "",
                "schedule": {"type": "daily", "time": "09:00", "timezone": "Asia/Shanghai"},
                "status": "enabled",
                "next_run_at": "2026-07-20T01:00:00+00:00",
                "last_run_at": "2026-07-19T01:00:00+00:00",
                "last_result": None,
                "last_error": None,
                "run_count": 2,
                "revision": 3,
                "created_at": "2026-07-18T01:00:00+00:00",
                "updated_at": "2026-07-19T01:00:00+00:00",
            }, ensure_ascii=False),
            "utf-8",
        )
        migrated = self.store.read("cron_1234abcd")
        self.assertEqual(migrated["type"], "daily")
        self.assertEqual(migrated["time"], "09:00")
        self.assertEqual(migrated["next_run_at"], "2026-07-20T09:00:00+08:00")
        self.assertEqual(migrated["latest_run_at"], "2026-07-19T09:00:00+08:00")
        self.assertEqual(migrated["successful_runs"], 2)
        self.assertEqual(migrated["exec_mode"], "agent")
        self.assertNotIn("system_key", migrated)
        self.assertNotIn("schedule", migrated)
        self.assertEqual(json.loads(path.read_text("utf-8")), migrated)

    def test_previous_flat_schema_gains_execution_defaults(self) -> None:
        task = self._task()
        task.pop("exec_mode")
        for key in ("schema_version", "retry_attempts", "retry_at", *CRON_RETRY_DEFAULTS):
            task.pop(key)
        directory = self.root / "users" / "alice" / "task_cron"
        directory.mkdir(parents=True)
        path = directory / f"{task['task_id']}.json"
        path.write_text(json.dumps(task, ensure_ascii=False), "utf-8")
        migrated = self.store.read(task["task_id"])
        self.assertEqual(migrated["exec_mode"], "agent")
        self.assertNotIn("system_key", migrated)

    def test_system_store_accepts_empty_user_and_prompt(self) -> None:
        store = CronStore(self.root, "__system__", system=True)
        task = normalize_task(
            task_id="memory_promotion",
            title="promotion",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=30,
            next_run_at="2026-07-20T10:00:00+08:00",
            exec_mode="system",
            action="memory_promotion",
        )
        stored = store.create(task)
        self.assertEqual(stored["action"], "memory_promotion")
        self.assertTrue((self.root / "cron" / "task_cron_system" / "memory_promotion.json").is_file())

    def test_recover_running_uses_beijing_time(self) -> None:
        task = self.store.create(self._task(status="running"))
        self.assertEqual(self.store.recover_interrupted(), [task["task_id"]])
        recovered = self.store.read(task["task_id"])
        self.assertEqual(recovered["status"], "paused")
        self.assertEqual(recovered["next_run_at"], "")
        self.assertEqual(recovered["last_stop_reason"], "interrupted_pending_confirmation")
        self.assertTrue(recovered["attempt_id"])

    def test_user_task_count_has_a_hard_limit(self) -> None:
        with patch("run.scheduler.cron_store.MAX_USER_TASKS", 1):
            self.store.create(self._task())
            with self.assertRaises(CronConflictError):
                self.store.create(self._task())

    def test_run_limit_reached_normalizes_to_completed(self) -> None:
        task = self._task(max_runs=2, successful_runs=2)
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["next_run_at"], "")


class ScheduleTests(unittest.TestCase):
    def test_recurring_and_daily_are_beijing(self) -> None:
        after = datetime(2026, 7, 20, 8, 0, tzinfo=BEIJING)
        self.assertEqual(
            compute_next_run({"type": "recurring", "interval_seconds": 30}, after=after),
            "2026-07-20T08:00:30+08:00",
        )
        self.assertEqual(
            compute_next_run({"type": "daily", "time": "09:00"}, after=after),
            "2026-07-20T09:00:00+08:00",
        )
        after_late = after.replace(hour=10)
        self.assertEqual(
            compute_next_run({"type": "daily", "time": "09:00"}, after=after_late),
            "2026-07-21T09:00:00+08:00",
        )

    def test_once_converts_old_utc_value(self) -> None:
        result = compute_next_run({"type": "once", "next_run_at": "2026-07-20T01:00:00Z"})
        self.assertEqual(result, "2026-07-20T09:00:00+08:00")

    def test_weekly_monthly_multiple_times_and_active_range(self) -> None:
        after = datetime(2026, 9, 25, 10, 0, tzinfo=BEIJING)  # Friday
        self.assertEqual(
            compute_next_run(
                {"type": "weekly", "weekdays": [1, 5], "times": ["09:00", "20:00"]},
                after=after,
            ),
            "2026-09-25T20:00:00+08:00",
        )
        self.assertEqual(
            compute_next_run(
                {"type": "monthly", "month_days": [31], "time": "09:00"},
                after=datetime(2026, 9, 30, 10, 0, tzinfo=BEIJING),
            ),
            "2026-10-31T09:00:00+08:00",
        )
        self.assertEqual(
            compute_next_run(
                {"type": "daily", "time": "09:00", "start_date": "2026-12-02", "end_date": "2026-12-12"},
                after=after,
            ),
            "2026-12-02T09:00:00+08:00",
        )
        self.assertEqual(
            compute_next_run(
                {"type": "daily", "time": "09:00", "end_date": "2026-09-25"},
                after=after,
            ),
            "",
        )

    def test_is_due_compares_aware_times(self) -> None:
        now = datetime(2026, 7, 20, 9, 0, tzinfo=BEIJING)
        self.assertTrue(is_due("2026-07-20T08:59:59+08:00", now=now))
        self.assertFalse(is_due("2026-07-20T09:00:01+08:00", now=now))
        self.assertFalse(is_due("", now=now))


class CronServiceTests(unittest.TestCase):
    def test_time_plan_flat_output_becomes_flat_once_task(self) -> None:
        class Runner:
            def __init__(self, *args, **kwargs):
                pass

            def run(self, name, input_data):
                self.name = name
                self.input_data = input_data
                return SimpleNamespace(data={
                    "action": "create",
                    "title": "once",
                    "prompt": "do it",
                    "type": "once",
                    "next_run_at": "2026-07-20T09:00:00+08:00",
                })

        with tempfile.TemporaryDirectory() as directory, patch("cron.service.AgentRunner", Runner):
            task = generate_cron_task(
                root=Path(directory),
                user="alice",
                user_request="明天执行",
                config={},
            )
        self.assertEqual(task["type"], "once")
        self.assertEqual(task["next_run_at"], "2026-07-20T09:00:00+08:00")
        self.assertEqual(task["exec_mode"], "agent")
        self.assertNotIn("system_key", task)
        self.assertNotIn("schedule", task)

    def test_time_plan_edit_preserves_schedule_and_applies_only_explicit_timeout_selection(self) -> None:
        task = normalize_task(title="fixture", prompt="test", user="alice", type="recurring",
                              interval_seconds=60, timeout=90, next_run_at="2030-01-01T03:00:00+08:00")
        with tempfile.TemporaryDirectory() as directory, patch("cron.service.AgentRunner") as runner:
            parse = runner.return_value.run
            root = Path(directory)
            for change, expected in (
                ({}, {"timeout": 90}),
                ({"no_timeout": True}, {"no_timeout": True}),
                ({"timeout": 300}, {"timeout": 300}),
                ({"clear_timeout": True}, {}),
            ):
                with self.subTest(change=change):
                    parse.return_value = SimpleNamespace(data={"action": "edit", **change})
                    before = task["next_run_at"]
                    task = edit_cron_task(root=root, user="alice", task=task, edit_request="测试变更", config={})
                    self.assertEqual(task["next_run_at"], before)
                    self.assertEqual({key: task[key] for key in ("timeout", "no_timeout") if key in task}, expected)
            parse.return_value = SimpleNamespace(data={"action": "edit", "no_timeout": True, "clear_timeout": True})
            with self.assertRaisesRegex(CronGenerationError, "不能同时"):
                edit_cron_task(root=root, user="alice", task=task, edit_request="测试冲突", config={})

    def test_edit_can_replace_multiple_times_with_one_time(self) -> None:
        existing = normalize_task(
            title="weekly",
            prompt="do it",
            user="alice",
            type="weekly",
            times=["09:00", "20:00"],
            weekdays=[1, 5],
            next_run_at="2026-09-25T20:00:00+08:00",
        )

        class Runner:
            def __init__(self, *args, **kwargs):
                pass

            def run(self, name, input_data):
                return SimpleNamespace(data={
                    "action": "edit",
                    "title": "weekly",
                    "prompt": "do it",
                    "type": "weekly",
                    "time": "12:30",
                    "weekdays": [1, 5],
                })

        with tempfile.TemporaryDirectory() as directory, patch("cron.service.AgentRunner", Runner):
            task = edit_cron_task(
                root=Path(directory),
                user="alice",
                task=existing,
                edit_request="改成中午十二点半",
                config={},
            )
        self.assertEqual(task["time"], "12:30")
        self.assertNotIn("times", task)


class ExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CronStore(self.root, "alice")

    def _create(self, task_type="recurring", **overrides):
        kwargs: dict[str, Any] = {
            "title": "run",
            "prompt": "do work",
            "user": "alice",
            "type": task_type,
            "next_run_at": "2026-07-20T09:00:00+08:00",
        }
        if task_type == "recurring":
            kwargs["interval_seconds"] = 60
        kwargs.update(overrides)
        return self.store.create(normalize_task(**kwargs))

    def test_timeout_precedence_and_no_timeout(self) -> None:
        self.assertEqual(cron_task_timeout({}, {}), 1800)
        self.assertEqual(cron_task_timeout({}, {"agent_runtime": {"default_timeout": 45}}), 45)
        self.assertEqual(cron_task_timeout({"timeout": 90}, {"agent_runtime": {"default_timeout": 45}}), 90)
        self.assertIsNone(cron_task_timeout({"no_timeout": True}, {}))

    def test_task_override_timeout_marks_timed_out_and_cancels(self) -> None:
        task = self._create("once", timeout=1)

        def handle(*args, cancel_event, **kwargs):
            self.assertTrue(cancel_event.wait(4))
            return {"status": "completed"}

        with patch("cron.executor.handle_request", side_effect=handle):
            result = execute_cron_task(root=self.root, user="alice", task_id=task["task_id"],
                                       config={"agent_runtime": {"default_timeout": 60}})
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(result["last_stop_reason"], "timeout")
        self.assertEqual(result["next_run_at"], "")
        self.assertEqual(result["successful_runs"], 0)
        self.assertEqual(self.store.read(task["task_id"])["status"], "timed_out")

    def test_unlimited_attempt_still_honors_external_cancellation(self) -> None:
        task = self._create(no_timeout=True)
        parent, passed_deadline = threading.Event(), threading.Event()

        def handle(*args, cancel_event, **kwargs):
            self.assertFalse(cancel_event.wait(.15))
            passed_deadline.set()
            self.assertTrue(cancel_event.wait(4))

        with patch("cron.executor.handle_request", side_effect=handle), ThreadPoolExecutor(1) as pool:
            future = pool.submit(execute_cron_task, root=self.root, user="alice", task_id=task["task_id"],
                                 config={"agent_runtime": {"default_timeout": .03}}, cancel_event=parent)
            try:
                self.assertTrue(passed_deadline.wait(4))
                self.assertEqual(self.store.read(task["task_id"])["status"], "running")
            finally:
                parent.set()
            result = future.result(timeout=4)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["last_stop_reason"], "cancelled")

    def test_agent_mode_enters_handle_request(self) -> None:
        task = self._create()
        transport_registry = object()
        with patch("cron.executor.handle_request", return_value={"status": "completed", "text": "ok"}) as handled, \
             patch("cron.executor.queue_memory_extraction") as queued, \
             patch("cron.executor.close_session") as closed:
            result = execute_cron_task(
                root=self.root, user="alice", task_id=task["task_id"], config={},
                transport_registry=transport_registry,
            )
        request = handled.call_args.args[0]
        self.assertEqual(request["source"], f"background:cron:{task['task_id']}")
        self.assertTrue(request["session_id"].startswith("conv_"))
        self.assertEqual(request["prompt"], "do work")
        self.assertIs(request["_transport_registry"], transport_registry)
        self.assertEqual(result["status"], "enabled")
        self.assertTrue(result["latest_run_at"].endswith("+08:00"))
        session_id = request["session_id"]
        queued.assert_called_once_with(
            self.root, "alice", request["source"], session_id, reason="cron_session_closed"
        )
        closed.assert_called_once_with(self.root, "alice", request["source"], session_id)

    def test_session_sweep_system_task_uses_configured_idle_threshold(self) -> None:
        (self.root / "users" / "alice").mkdir(parents=True)
        with patch("run.scheduler.session_sweep.sweep_idle_sessions", return_value={"closed": 0}) as sweep:
            result = execute_cron_task(
                root=self.root,
                user="alice",
                task_id="session_lifecycle_sweep",
                config={"cron": {"session_idle_close_seconds": 7200}},
                system_task={
                    "task_id": "session_lifecycle_sweep",
                    "exec_mode": "system",
                    "action": "session_lifecycle_sweep",
                },
            )
        self.assertEqual(result, {"closed": 0, "data_changed": False})
        sweep.assert_called_once_with(self.root, "alice", idle_seconds=7200)

    def test_session_sweep_system_task_rejects_too_small_or_invalid_threshold(self) -> None:
        (self.root / "users" / "alice").mkdir(parents=True)
        with patch("run.scheduler.session_sweep.sweep_idle_sessions", return_value={}) as sweep:
            execute_cron_task(
                root=self.root, user="alice", task_id="session_lifecycle_sweep",
                config={"cron": {"session_idle_close_seconds": 1}},
                system_task={"exec_mode": "system", "action": "session_lifecycle_sweep"},
            )
            execute_cron_task(
                root=self.root, user="alice", task_id="session_lifecycle_sweep",
                config={"cron": {"session_idle_close_seconds": "bad"}},
                system_task={"exec_mode": "system", "action": "session_lifecycle_sweep"},
            )
        self.assertEqual(sweep.call_args_list[0].kwargs["idle_seconds"], 3600)
        self.assertEqual(sweep.call_args_list[1].kwargs["idle_seconds"], 86400)

    def test_session_sweep_task_is_registered(self) -> None:
        task = ensure_session_sweep_task(self.root)
        self.assertEqual(task["task_id"], "session_lifecycle_sweep")
        self.assertEqual(task["action"], "session_lifecycle_sweep")
        self.assertEqual(task["interval_seconds"], 3600)

    def test_once_completes_and_failure_has_safe_error(self) -> None:
        once = self._create("once")
        with patch("cron.executor.handle_request", return_value={"status": "completed", "text": "ok"}):
            completed = execute_cron_task(
                root=self.root, user="alice", task_id=once["task_id"], config={},
            )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["next_run_at"], "")

        recurring = self._create()
        with patch("cron.executor.handle_request", side_effect=RuntimeError("boom")):
            failed = execute_cron_task(
                root=self.root, user="alice", task_id=recurring["task_id"], config={},
            )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["_execution_error"]["type"], "RuntimeError")
        self.assertEqual(failed["_execution_error"]["message"], "boom")
        self.assertNotIn("last_error", failed)
        self.assertNotIn("last_result", failed)

    def test_failed_agent_task_still_closes_background_session(self) -> None:
        recurring = self._create()
        with patch("cron.executor.handle_request", side_effect=RuntimeError("boom")) as handled, \
             patch("cron.executor.queue_memory_extraction") as queued, \
             patch("cron.executor.close_session") as closed:
            failed = execute_cron_task(
                root=self.root,
                user="alice",
                task_id=recurring["task_id"],
                config={},
            )
        request = handled.call_args.args[0]
        queued.assert_called_once_with(
            self.root,
            "alice",
            request["source"],
            request["session_id"],
            reason="cron_session_closed",
        )
        closed.assert_called_once_with(
            self.root, "alice", request["source"], request["session_id"]
        )
        self.assertEqual(failed["status"], "failed")

    def test_success_count_limit_completes_repeating_task(self) -> None:
        task = self._create(max_runs=2)
        with patch("cron.executor.handle_request", return_value={"status": "completed", "text": "ok"}):
            first = execute_cron_task(root=self.root, user="alice", task_id=task["task_id"], config={})
            second = execute_cron_task(root=self.root, user="alice", task_id=task["task_id"], config={})
        self.assertEqual(first["status"], "enabled")
        self.assertEqual(first["successful_runs"], 1)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["successful_runs"], 2)
        self.assertEqual(second["next_run_at"], "")

    def test_cancel_before_run_reverts_claim(self) -> None:
        task = self._create()
        stopped = threading.Event()
        stopped.set()
        with patch("cron.executor.handle_request") as handled:
            result = execute_cron_task(
                root=self.root,
                user="alice",
                task_id=task["task_id"],
                config={},
                cancel_event=stopped,
            )
        handled.assert_not_called()
        self.assertEqual(result["status"], "enabled")

    def test_subagent_mode_bypasses_main_agent(self) -> None:
        task = self._create(
            exec_mode="subagent",
            prompt=json.dumps({
                "subagent": "memory_temporary_important",
                "input": {"trigger": "periodic_scan"},
            }),
        )

        runner = SimpleNamespace(
            run=MagicMock(return_value=SimpleNamespace(data={}))
        )
        with patch("cron.executor.AgentRunner", return_value=runner) as runner_type, patch(
            "cron.executor.handle_request"
        ) as handled:
            result = execute_cron_task(
                root=self.root, user="alice", task_id=task["task_id"], config={},
            )
        runner_type.assert_called_once()
        self.assertIsInstance(runner.run.call_args.kwargs["cancel_event"], threading.Event)
        runner.run.assert_called_once_with(
            "memory_temporary_important",
            {"trigger": "periodic_scan"},
            cancel_event=runner.run.call_args.kwargs["cancel_event"],
            task_id=f"agent-task-{result['attempt_id']}",
            event_callback=ANY,
        )
        handled.assert_not_called()
        self.assertEqual(result["status"], "enabled")

    def test_review_lease_waits_for_worker_exit_and_recovers_orphan_status(self) -> None:
        from concurrent.futures import Future
        from cron.important_review import ImportantReview
        from run.memory import connection

        class PendingTimeout(TimeoutError):
            completion_future: Future[None] = Future()

        def timeout():
            raise PendingTimeout()

        for user in ("alice", "bob"):
            (self.root / "users" / user).mkdir(parents=True, exist_ok=True)
        with self.assertRaises(PendingTimeout):
            ImportantReview(self.root, "alice").run(timeout)
        try:
            self.assertEqual(ImportantReview(self.root, "alice").run(timeout)["status"], "skipped")
            self.assertEqual(ImportantReview(self.root, "bob").run(lambda: {"status": "cancelled"})["status"],
                             "cancelled")
        finally:
            PendingTimeout.completion_future.set_result(None)
        self.assertEqual(ImportantReview(self.root, "alice").status(), "failed")
        with connection(self.root, "alice", write=True) as db:
            db.execute("UPDATE memory_meta SET value='running' WHERE key='important_review'")
        self.assertEqual(ImportantReview(self.root, "alice").status(), "interrupted")

    def test_system_memory_review_exposes_persisted_update_metadata(self) -> None:
        from run.memory import MemoryStore
        from plugins.memory_manage.important_view import apply_important_memory_view

        (self.root / "users/alice").mkdir(parents=True, exist_ok=True)
        MemoryStore(self.root, "alice", {}).create_fragment("seven_days", "important.md", "fact")
        update = {
            "featured": ["important.md"], "export": "published",
        }
        runner = SimpleNamespace(
            run=MagicMock(
                return_value=SimpleNamespace(
                    data={"content": "private model output"},
                    metadata={"important_memory_update": update},
                )
            )
        )
        def publish(*args, **kwargs):
            update.update(apply_important_memory_view(self.root, "alice", {}, "private model output",
                                                       [{"tier": "seven_days", "filename": "important.md"}]))
            return runner.run.return_value

        runner.run.side_effect = publish
        with patch("cron.system_tasks.AgentRunner", return_value=runner):
            result = execute_cron_task(
                root=self.root,
                user="alice",
                task_id="memory_periodic_scan",
                config={},
                system_task={
                    "task_id": "memory_periodic_scan",
                    "exec_mode": "system",
                    "action": "periodic_scan",
                },
            )

        self.assertEqual(result["memory_update"], update)
        self.assertTrue(result["data_changed"])
        runner.run.assert_called_once_with(
            "memory_temporary_important",
            {"trigger": "periodic_scan"},
            cancel_event=None,
            task_id="memory_periodic_scan",
        )

    def test_function_mode_uses_whitelisted_internal_function(self) -> None:
        task = self._create(
            exec_mode="function",
            prompt=json.dumps({"function": "cron.review_due.scan_and_promote"}),
        )
        with patch(
            "cron.executor._execute_internal_function",
            return_value={"status": "skipped", "requested": 0},
        ) as called, patch("cron.executor.handle_request") as handled:
            result = execute_cron_task(
                root=self.root, user="alice", task_id=task["task_id"], config={},
            )
        called.assert_called_once()
        handled.assert_not_called()
        self.assertEqual(result["status"], "enabled")

    def test_system_module_updates_support_update_and_main(self) -> None:
        modules = (
            ("sense", "module.yaml", "update_entry", "update"),
            ("sense", "module.yaml", "main_entry", "main"),
            ("expand/global", "module.yaml", "expand_entry", "main"),
        )
        for parent, manifest, name, function_name in modules:
            directory = self.root / parent / name
            directory.mkdir(parents=True)
            (directory / manifest).write_text(
                json.dumps({
                    "kind": "sense" if parent == "sense" else "expand", "name": name,
                    "explain": "fixture", "health": "正常", "update_script": "data_update.py",
                    "input_open": True, "input_file": "data.md", "control_open": False,
                }),
                "utf-8",
            )
            (directory / "data.md").write_text("snapshot", "utf-8")
            (directory / "data_update.py").write_text(
                "from pathlib import Path\n"
                f"def {function_name}():\n"
                "    Path(__file__).with_name('updated.txt').write_text('ok', 'utf-8')\n",
                "utf-8",
            )

        sense = execute_cron_task(
            root=self.root,
            user="__system__",
            task_id="perception_update",
            config={},
            system_task={
                "task_id": "perception_update",
                "exec_mode": "system",
                "action": "perception_update",
            },
        )
        expand = execute_cron_task(
            root=self.root,
            user="__system__",
            task_id="expand_update",
            config={},
            system_task={
                "task_id": "expand_update",
                "exec_mode": "system",
                "action": "expand_update",
            },
        )

        self.assertEqual(sense["status"], "completed")
        self.assertEqual(set(sense["updated"]), {"main_entry", "update_entry"})
        self.assertEqual(expand["updated"], ["global/expand_entry"])
        for parent, _, name, _ in modules:
            self.assertEqual(
                (self.root / parent / name / "updated.txt").read_text("utf-8"),
                "ok",
            )

    def test_system_module_update_reports_unsafe_and_invalid_entries(self) -> None:
        sense = self.root / "sense"
        outside = self.root / "outside.py"
        outside.write_text("def update():\n    raise AssertionError('must not run')\n", "utf-8")

        escape = sense / "escape"
        escape.mkdir(parents=True)
        (escape / "module.yaml").write_text(
            json.dumps({
                "kind": "sense", "name": "escape", "explain": "fixture", "health": "正常",
                "update_script": "../../outside.py", "input_open": False, "control_open": False,
            }),
            "utf-8",
        )
        invalid = sense / "invalid_json"
        invalid.mkdir()
        (invalid / "module.yaml").write_text("{", "utf-8")
        missing_callable = sense / "missing_callable"
        missing_callable.mkdir()
        (missing_callable / "module.yaml").write_text(
            json.dumps({
                "kind": "sense", "name": "missing_callable", "explain": "fixture",
                "health": "正常", "update_script": "data_update.py",
                "input_open": False, "control_open": False,
            }),
            "utf-8",
        )
        (missing_callable / "data_update.py").write_text("VALUE = 1\n", "utf-8")

        result = execute_cron_task(
            root=self.root,
            user="__system__",
            task_id="perception_update",
            config={},
            system_task={
                "task_id": "perception_update",
                "exec_mode": "system",
                "action": "perception_update",
            },
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            set(result["failed"]),
            {"escape", "invalid_json", "missing_callable"},
        )
        reasons = {item["module"]: item["reason"] for item in result["errors"]}
        self.assertIn("path_escape", reasons["escape"])
        self.assertIn("unreadable", reasons["invalid_json"])
        self.assertIn("update() 或 main()", reasons["missing_callable"])

    def test_expand_updates_are_scoped_to_system_roots_or_one_user(self) -> None:
        modules = (
            (self.root / "expand" / "global" / "global_weather", "global"),
            (self.root / "expand" / "share" / "shared_weather", "shared"),
            (self.root / "users" / "alice" / "expand" / "alice_weather", "alice"),
            (self.root / "users" / "bob" / "expand" / "bob_weather", "bob"),
        )
        for directory, marker in modules:
            directory.mkdir(parents=True)
            (directory / "module.yaml").write_text(
                json.dumps({
                    "kind": "expand", "name": marker, "explain": "fixture",
                    "update_script": "data_update.py", "health": "异常",
                    "input_open": True, "input_file": "data.md", "control_open": False,
                }),
                "utf-8",
            )
            (directory / "data.md").write_text("snapshot", "utf-8")
            (directory / "data_update.py").write_text(
                "from pathlib import Path\n"
                "def update():\n"
                f"    Path(__file__).with_name('updated.txt').write_text('{marker}', 'utf-8')\n"
                "    return {'ok': True, 'resources': [{"
                "'path': 'updated.txt', 'kind': 'document', 'label': '采集结果'}]}\n",
                "utf-8",
            )

        task = {
            "task_id": "expand_update",
            "exec_mode": "system",
            "action": "expand_update",
        }
        system_result = execute_cron_task(
            root=self.root,
            user="__system__",
            task_id="expand_update",
            config={},
            system_task=task,
        )
        self.assertEqual(
            system_result["updated"],
            ["global/global_weather", "shared/shared_weather"],
        )
        self.assertTrue((modules[0][0] / "updated.txt").is_file())
        self.assertTrue((modules[1][0] / "updated.txt").is_file())
        global_runtime = json.loads((modules[0][0] / "_runtime.json").read_text("utf-8"))
        self.assertEqual(global_runtime["update"]["status"], "completed")
        self.assertEqual(global_runtime["update"]["resources"][0]["path"], "updated.txt")
        self.assertFalse((modules[2][0] / "updated.txt").exists())
        self.assertFalse((modules[3][0] / "updated.txt").exists())

        alice_result = execute_cron_task(
            root=self.root,
            user="alice",
            task_id="expand_update",
            config={},
            system_task=task,
        )
        self.assertEqual(alice_result["updated"], ["alice_weather"])
        self.assertEqual(alice_result["user"], "alice")
        self.assertTrue((modules[2][0] / "updated.txt").is_file())
        self.assertFalse((modules[3][0] / "updated.txt").exists())

    def test_module_failure_result_is_not_reported_as_success(self) -> None:
        module = self.root / "users" / "alice" / "expand" / "broken"
        module.mkdir(parents=True)
        manifest_path = module / "module.yaml"
        manifest_path.write_text(
            json.dumps({
                "kind": "expand", "name": "broken", "explain": "fixture",
                "update_script": "data_update.py", "health": "正常",
                "recent_update": "2026-07-20 08:00:00",
                "input_open": True, "input_file": "data.md", "control_open": False,
            }),
            "utf-8",
        )
        (module / "data.md").write_text("snapshot", "utf-8")
        (module / "data_update.py").write_text(
            "def update():\n"
            "    return {'ok': False, 'error': 'sensor offline'}\n",
            "utf-8",
        )

        result = execute_cron_task(
            root=self.root,
            user="alice",
            task_id="expand_update",
            config={},
            system_task={
                "task_id": "expand_update",
                "exec_mode": "system",
                "action": "expand_update",
            },
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed"], ["broken"])
        self.assertIn("sensor offline", result["errors"][0]["reason"])
        manifest = yaml.safe_load(manifest_path.read_text("utf-8"))
        self.assertEqual(manifest["health"], "异常")
        self.assertEqual(manifest["recent_update"], "2026-07-20 08:00:00")

    def test_module_update_timeout_marks_module_failed(self) -> None:
        module = self.root / "users" / "alice" / "expand" / "slow"
        module.mkdir(parents=True)
        manifest_path = module / "module.yaml"
        manifest_path.write_text(
            json.dumps({
                "kind": "expand", "name": "slow", "explain": "fixture",
                "update_script": "data_update.py", "health": "正常",
                "input_open": True, "input_file": "data.md", "control_open": False,
            }),
            "utf-8",
        )
        (module / "data.md").write_text("snapshot", "utf-8")
        (module / "data_update.py").write_text(
            "import time\n"
            "def update():\n"
            "    time.sleep(1)\n",
            "utf-8",
        )

        result = execute_cron_task(
            root=self.root,
            user="alice",
            task_id="expand_update",
            config={"task_cron_system": {"module_update_timeout": 0.05}},
            system_task={
                "task_id": "expand_update",
                "exec_mode": "system",
                "action": "expand_update",
            },
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][0]["exception_type"], "TimeoutExpired")
        self.assertIn("0.05 秒", result["errors"][0]["reason"])
        self.assertEqual(
            yaml.safe_load(manifest_path.read_text("utf-8"))["health"],
            "异常",
        )

    def test_user_expand_rejects_linked_user_directory(self) -> None:
        user_root = self.root / "users" / "alice"
        user_root.mkdir(parents=True)
        with patch(
            "cron.executor._is_link_or_junction",
            side_effect=lambda path: path == user_root,
        ):
            result = execute_cron_task(
                root=self.root,
                user="alice",
                task_id="expand_update",
                config={},
                system_task={
                    "task_id": "expand_update",
                    "exec_mode": "system",
                    "action": "expand_update",
                },
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed"], ["alice"])
        self.assertIn("符号链接或目录联接", result["errors"][0]["reason"])


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {
            "agents": {
                "important_memory_review_hours": 3,
                "daily_memory_review_time": "03:15",
            },
            "task_cron_system": {
                "sense_update_rate": 5,
                "expand_update_rate": 7,
            },
        }

    def test_system_tasks_are_flat_idempotent_and_self_describing(self) -> None:
        first = ensure_memory_maintenance_tasks(self.root, self.config)
        promotion = ensure_memory_promotion_task(self.root)
        perception = ensure_perception_task(self.root, self.config)
        expand = ensure_expand_task(self.root, self.config)
        second = ensure_memory_maintenance_tasks(self.root, self.config)
        self.assertEqual(perception, ensure_perception_task(self.root, self.config))
        self.assertEqual(expand, ensure_expand_task(self.root, self.config))
        self.assertEqual(first, second)
        system_store = CronStore(self.root, "__system__", system=True)
        self.assertEqual(len(system_store.list_tasks()), 5)
        self.assertEqual(CronStore(self.root, "alice").list_tasks(), [])
        periodic = next(item for item in first if item["type"] == "recurring")
        daily = next(item for item in first if item["type"] == "daily")
        self.assertEqual(periodic["interval_seconds"], 10800)
        self.assertEqual(daily["times"], ["03:15"])
        self.assertEqual(daily["action"], "memory_fragment_defrag")
        self.assertEqual(periodic["exec_mode"], "system")
        self.assertEqual(periodic["action"], "periodic_scan")
        self.assertEqual(periodic["prompt"], "")
        self.assertEqual(periodic["user"], "")
        self.assertEqual(promotion["interval_seconds"], 30)
        self.assertEqual(promotion["exec_mode"], "system")
        self.assertEqual(promotion["action"], "memory_promotion")
        self.assertEqual(perception["interval_seconds"], 5)
        self.assertEqual(perception["action"], "perception_update")
        self.assertEqual(expand["interval_seconds"], 7)
        self.assertEqual(expand["action"], "expand_update")
        self.assertTrue(
            all("system_key" not in task for task in [*first, promotion, perception, expand])
        )

    def test_reconcile_keeps_interrupted_system_task_paused(self) -> None:
        store = CronStore(self.root, "__system__", system=True)
        task = normalize_task(
            task_id="memory_promotion",
            title="记忆碎片到期晋升检查",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=30,
            next_run_at="",
            exec_mode="system",
            action="memory_promotion",
            status="paused",
        )
        task["last_stop_reason"] = "interrupted_pending_confirmation"
        store.create(task)

        reconciled = ensure_memory_promotion_task(self.root)

        self.assertEqual(reconciled["status"], "paused")
        self.assertEqual(reconciled["next_run_at"], "")
        self.assertEqual(
            reconciled["last_stop_reason"],
            "interrupted_pending_confirmation",
        )

    def test_defrag_schedule_migrates_legacy_time_and_coalesces_missed_slots(self) -> None:
        from run.config import memory_review_times
        from run.memory import MemoryStore

        user_dir = self.root / "users" / "alice"
        user_dir.mkdir(parents=True)
        (user_dir / "user_config.yaml").write_text("{}", "utf-8")
        (self.root / "config").mkdir()
        config = {"agents": {"daily_memory_review_time": "21:00，02:00, 14:00, 02:00"},
                  "cron": {"avoid_congestion": False}}
        (self.root / "config" / "global_config.yaml").write_text(yaml.safe_dump(config), "utf-8")
        MemoryStore(self.root, "alice", {}).create_fragment("seven_days", "test", "待核对的测试事实")
        self.assertEqual(memory_review_times({}), ["02:00"])
        self.assertEqual(memory_review_times(config), ["02:00", "14:00", "21:00"])
        store = CronStore(self.root, "__system__", system=True)
        task_id = "memory_daily_consolidate"
        start = datetime(2026, 12, 8, 0, 0, tzinfo=BEIJING)
        legacy = normalize_task(task_id=task_id, title="旧巡检", prompt="", user="", type="daily",
                                time="02:00", next_run_at=start.replace(hour=2).isoformat(),
                                exec_mode="system", action="daily_consolidate")
        store.create(legacy)
        with patch("cron.scheduler.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            ensure_memory_maintenance_tasks(self.root, config)
            daily = store.read(task_id)
            self.assertNotIn("time", daily)
            self.assertEqual(daily["times"], ["02:00", "14:00", "21:00"])
            self.assertEqual(daily["action"], "memory_fragment_defrag")
            self.assertEqual(daily["next_run_at"], legacy["next_run_at"])

            # Resume after the previous day's three slots and today's 02:00.
            clock.now.return_value = start + timedelta(days=1, hours=9, minutes=30)
            completed = []
            errors = []
            scheduler = CronScheduler(self.root, config=config,
                                      system_actions={"memory_fragment_defrag"}, include_user_tasks=False,
                                      on_task_executed=lambda user, ident, result: completed.append((user, ident, result)),
                                      on_error=lambda user, error: errors.append((user, error)))
            self.assertEqual(scheduler.scan_once(), 1, errors)
            self.assertEqual(scheduler.scan_once(), 0)
            self.assertEqual(errors, [])
            self.assertEqual([(user, ident, r["status"]) for user, ident, r in completed],
                             [("alice", task_id, "completed")])
            self.assertEqual(completed[0][2]["requested"], 0)
            self.assertEqual(completed[0][2]["archive_pending"], 0)
            path = self.root / "cron" / "task_cron_system" / f"{task_id}.json"
            self.assertEqual(json.loads(path.read_text("utf-8"))["next_run_at"],
                             (start + timedelta(days=1, hours=14)).isoformat())

    def test_system_summary_keeps_bounded_important_memory_update_diagnostics(self) -> None:
        summary = _system_result_summary(
            {
                "status": "completed",
                "action": "periodic_scan",
                "memory_update": {
                    "featured": ["a.md", "b.md"],
                    "content": "must not enter logs",
                },
            }
        )

        self.assertEqual(summary["memory_update"], {"featured": ["a.md", "b.md"]})
        self.assertNotIn("must not enter logs", json.dumps(summary))

    def test_system_execution_is_written_to_sqlite(self) -> None:
        # This tests persistence, not retention. A fixed July event expires
        # under the real 90-day policy as the calendar advances.
        executed_at = datetime.now(BEIJING)

        _append_system_execution(
            self.root,
            user="alice",
            task_id="memory_periodic_scan",
            executed_at=executed_at,
            duration_ms=18,
            result={"status": "completed"},
        )

        store = LogStore(self.root)
        self.assertEqual(len(store.list_cron("alice")), 1)

    def test_global_update_rates_default_fallback_and_recalibrate(self) -> None:
        perception = ensure_perception_task(self.root, {})
        expand = ensure_expand_task(
            self.root,
            {"task_cron_system": {"expand_update_rate": False}},
        )
        self.assertEqual(perception["interval_seconds"], 5)
        self.assertEqual(expand["interval_seconds"], 30)

        updated = ensure_perception_task(
            self.root,
            {"task_cron_system": {"sense_update_rate": 12}},
        )
        self.assertEqual(updated["interval_seconds"], 12)
        self.assertGreater(
            datetime.fromisoformat(updated["next_run_at"]),
            datetime.now(BEIJING),
        )

    def test_old_user_system_tasks_are_cleaned_before_new_tasks(self) -> None:
        directory = self.root / "users" / "alice" / "task_cron"
        directory.mkdir(parents=True)
        path = directory / "cron_1234abcd.json"
        path.write_text(
            json.dumps({
                "task_id": "cron_1234abcd",
                "title": "临时重要记忆定时巡检",
                "prompt": "old",
                "user": "alice",
                "type": "recurring",
                "interval_seconds": 10800,
                "next_run_at": "2026-07-20T09:00:00+08:00",
                "latest_run_at": "",
                "status": "enabled",
                "created_at": "2026-07-20T08:00:00+08:00",
                "exec_mode": "subagent",
                "system_key": "memory_temporary_important.periodic_scan",
            }, ensure_ascii=False),
            "utf-8",
        )
        self.assertEqual(cleanup_old_system_tasks(self.root, "alice"), 1)
        self.assertFalse(path.exists())
        self.assertEqual(json.loads((directory / ".before-v2" / path.name).read_text("utf-8"))["system_key"],
                         "memory_temporary_important.periodic_scan")
        ensure_memory_maintenance_tasks(self.root, self.config)
        self.assertEqual(CronStore(self.root, "alice").list_tasks(), [])

    def test_scan_executes_due_task(self) -> None:
        store = CronStore(self.root, "alice")
        task = store.create(normalize_task(
            title="due", prompt="run", user="alice", type="recurring",
            interval_seconds=60,
            next_run_at=(datetime.now(BEIJING) - timedelta(seconds=1)).isoformat(),
        ))
        transport_registry = object()
        with patch("cron.scheduler.execute_cron_task", return_value=task) as execute:
            count = CronScheduler(
                self.root,
                transport_registry=transport_registry,
            ).scan_once()
        self.assertEqual(count, 1)
        execute.assert_called_once()
        self.assertIs(
            execute.call_args.kwargs["transport_registry"],
            transport_registry,
        )

    def test_scan_does_not_retry_failed_user_task_with_default_policy(self) -> None:
        store = CronStore(self.root, "alice")
        task = store.create(normalize_task(
            title="failed", prompt="run", user="alice", type="recurring",
            interval_seconds=60, status="failed",
            next_run_at=(datetime.now(BEIJING) - timedelta(seconds=1)).isoformat(),
        ))
        with patch("cron.scheduler.execute_cron_task") as execute:
            count = CronScheduler(self.root).scan_once()
        self.assertEqual(count, 0)
        execute.assert_not_called()
        self.assertEqual(store.read(task["task_id"])["status"], "failed")

    def test_background_timeout_retains_claim_until_exit_and_is_not_replayed(self) -> None:
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "global_config.yaml").write_text("agent_runtime: {default_timeout: 30}", "utf-8")
        user_dir = self.root / "users" / "alice"
        user_dir.mkdir(parents=True)
        (user_dir / "user_config.yaml").write_text("agent_runtime: {default_timeout: 0.25}", "utf-8")
        store = CronStore(self.root, "alice")
        task = store.create(normalize_task(title="due", prompt="run", user="alice", type="recurring",
                                          next_run_at="2000-01-01T00:00:00+08:00"))
        task_id = task["task_id"]
        deadline_seen, release, exited = threading.Event(), threading.Event(), threading.Event()

        def handle(*args, cancel_event, **kwargs):
            self.assertTrue(cancel_event.wait(5))
            deadline_seen.set()
            self.assertTrue(release.wait(5))
            return {"status": "completed"}

        scheduler = CronScheduler(self.root, poll_interval=.05, on_task_executed=lambda *_: exited.set())
        with patch("cron.executor.handle_request", side_effect=handle) as handled:
            try:
                scheduler.start()
                self.assertTrue(deadline_seen.wait(5))
                self.assertEqual(store.read(task_id)["status"], "running")
                self.assertFalse(exited.is_set())
                with self.assertRaisesRegex(CronError, "无法领取"):
                    execute_cron_task(root=self.root, user="alice", task_id=task_id, config={})
                release.set()
                self.assertTrue(exited.wait(5))
                self.assertEqual(store.read(task_id)["status"], "timed_out")
                self.assertEqual(scheduler.scan_once(), 0)
                handled.assert_called_once()
                runs = LogStore(self.root).list_cron_for_task("alice", task_id, limit=5)
                self.assertEqual([run["status"] for run in runs], ["timed_out"])
                self.assertEqual(runs[0]["error"]["type"], "TimeoutError")
            finally:
                release.set()
                scheduler.stop()

    def test_scan_system_task_runs_for_every_user_then_advances_once(self) -> None:
        for user in ("alice", "bob"):
            (self.root / "users" / user).mkdir(parents=True)
        store = CronStore(self.root, "__system__", system=True)
        task = store.create(normalize_task(
            task_id="memory_promotion",
            title="promotion",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=30,
            next_run_at=(datetime.now(BEIJING) - timedelta(seconds=1)).isoformat(),
            exec_mode="system",
            action="memory_promotion",
        ))
        scheduler = CronScheduler(self.root)
        task_path = self.root / "cron" / "task_cron_system" / "memory_promotion.json"
        persisted_before = json.loads(task_path.read_text("utf-8"))
        with patch("cron.scheduler.execute_cron_task", return_value={"status": "completed", "data_changed": False}) as execute:
            count = scheduler.scan_once()
        self.assertEqual(count, 2)
        self.assertEqual({call.kwargs["user"] for call in execute.call_args_list}, {"alice", "bob"})
        self.assertTrue(all(call.kwargs["system_task"]["task_id"] == task["task_id"] for call in execute.call_args_list))
        advanced = store.read("memory_promotion")
        self.assertTrue(advanced["latest_run_at"])
        self.assertGreater(datetime.fromisoformat(advanced["next_run_at"]), datetime.now(BEIJING))
        persisted_during_run = json.loads(task_path.read_text("utf-8"))
        self.assertNotEqual(
            persisted_during_run["latest_run_at"], persisted_before["latest_run_at"]
        )
        self.assertEqual(LogStore(self.root).list_cron("alice"), [])
        self.assertEqual(LogStore(self.root).list_cron("bob"), [])

        scheduler.flush_persistence()
        records = LogStore(self.root).list_cron("alice") + LogStore(self.root).list_cron("bob")
        self.assertEqual({record["user"] for record in records}, {"alice", "bob"})
        self.assertTrue(all(record["task_id"] == "memory_promotion" for record in records))
        self.assertTrue(all(record["status"] == "success" for record in records))
        self.assertTrue(all(record["result"]["aggregated"] is True for record in records))
        self.assertTrue(all(record["result"]["runs"] == 1 for record in records))
        persisted_after_flush = json.loads(task_path.read_text("utf-8"))
        self.assertTrue(persisted_after_flush["latest_run_at"])

    def test_global_system_task_runs_once_and_keeps_diagnostics(self) -> None:
        for user in ("alice", "bob"):
            (self.root / "users" / user).mkdir(parents=True)
        store = CronStore(self.root, "__system__", system=True)
        task = store.create(normalize_task(
            task_id="perception_update",
            title="sense",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=5,
            next_run_at=(datetime.now(BEIJING) - timedelta(seconds=1)).isoformat(),
            exec_mode="system",
            action="perception_update",
        ))
        result = {
            "status": "partial",
            "category": "sense",
            "updated": ["good"],
            "failed": ["bad"],
            "errors": [{"module": "bad", "reason": "boom"}],
        }
        with patch("cron.scheduler.execute_cron_task", return_value=result) as execute:
            count = CronScheduler(self.root).scan_once()

        self.assertEqual(count, 1)
        self.assertEqual(execute.call_args.kwargs["user"], "__system__")
        self.assertEqual(execute.call_args.kwargs["config"], {})
        self.assertEqual(execute.call_args.kwargs["system_task"]["task_id"], task["task_id"])
        record = LogStore(self.root).list_cron("__system__")[0]
        self.assertEqual(record["user"], "__system__")
        self.assertEqual(record["status"], "partial")
        self.assertEqual(record["result"]["category"], "sense")
        self.assertEqual(record["result"]["failed"], ["bad"])
        self.assertEqual(record["result"]["errors"][0]["reason"], "boom")

    def test_expand_system_task_runs_shared_roots_then_each_user(self) -> None:
        for user in ("alice", "bob"):
            (self.root / "users" / user).mkdir(parents=True)
        store = CronStore(self.root, "__system__", system=True)
        task = store.create(normalize_task(
            task_id="expand_update",
            title="expand",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=5,
            next_run_at=(datetime.now(BEIJING) - timedelta(seconds=1)).isoformat(),
            exec_mode="system",
            action="expand_update",
        ))
        with patch(
            "cron.scheduler.execute_cron_task",
            return_value={"status": "completed", "category": "expand"},
        ) as execute:
            count = CronScheduler(self.root, config=self.config).scan_once()

        self.assertEqual(count, 3)
        calls = {call.kwargs["user"]: call.kwargs for call in execute.call_args_list}
        self.assertEqual(set(calls), {"__system__", "alice", "bob"})
        self.assertIs(calls["__system__"]["config"], self.config)
        self.assertNotIn("config", calls["alice"])
        self.assertNotIn("config", calls["bob"])
        self.assertTrue(
            all(call.kwargs["system_task"]["task_id"] == task["task_id"] for call in execute.call_args_list)
        )


if __name__ == "__main__":
    unittest.main()
