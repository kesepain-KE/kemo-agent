from __future__ import annotations

from tests.type_assertions import require_present

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from cron.executor import execute_cron_task
from cron.scheduler import CronScheduler
from plugins.task_time.tool import run as task_time
from provider.schema import ProviderError
from run.scheduler import BEIJING, CronStore, normalize_task
from web.app import create_app
from web.service import WebRunService


class CronCreationApiTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="kemo-cron-create-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "global_config.yaml").write_text("{}", encoding="utf-8")
        for user in ("alice", "bob"):
            (self.root / "users" / user).mkdir(parents=True)
            (self.root / "users" / user / "user_config.yaml").write_text("{}", encoding="utf-8")
        self.app = create_app(service=WebRunService(self.root))
        self.base = {"title": "Local test", "prompt": "Fixture only", "type": "daily", "time": "03:30"}

    def request(self, method: str, path: str, payload=None):
        async def invoke():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
                base_url="http://localhost",
            ) as client:
                return await client.request(method, path, json=payload)
        return asyncio.run(invoke())

    def create(self, payload):
        return self.request("POST", "/api/users/alice/tasks/crons", payload)

    def test_all_schedule_types_persist_and_are_user_scoped(self) -> None:
        for schedule in (
            {"type": "once", "next_run_at": "2030-01-01T09:00:00+08:00"},
            {"type": "daily", "time": "03:30"},
            {"type": "weekly", "times": ["09:00", "20:00"], "weekdays": [5, 1],
             "start_date": "2030-01-01", "end_date": "2030-12-31", "max_runs": 4},
            {"type": "monthly", "time": "09:00", "month_days": [1, 1]},
            {"type": "recurring", "interval_seconds": 60},
        ):
            with self.subTest(schedule=schedule):
                response = self.create({"title": "Local test", "prompt": "Fixture only", **schedule})
                self.assertEqual(response.status_code, 200, response.text)
                task_id = response.json()["cron_task"]["task_id"]
                stored = CronStore(self.root, "alice").read(task_id)
                self.assertEqual(stored["user"], "alice")
                self.assertEqual(stored["status"], "enabled")
                self.assertEqual(stored["exec_mode"], "agent")
                self.assertEqual(require_present(datetime.fromisoformat(stored["next_run_at"]).utcoffset()).total_seconds(), 28800)
                if schedule["type"] == "weekly":
                    self.assertEqual(stored["weekdays"], [1, 5])
                    self.assertEqual(stored["times"], ["09:00", "20:00"])
                if schedule["type"] == "monthly":
                    self.assertEqual(stored["month_days"], [1])
                detail = self.request("GET", f"/api/users/alice/tasks/crons/{task_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["cron_task"]["prompt"], "Fixture only")
                self.assertEqual(self.request("GET", f"/api/users/bob/tasks/crons/{task_id}").status_code, 404)

    def test_invalid_input_returns_400_without_creating_tasks(self) -> None:
        invalid = [
            {"type": {"value": "daily"}}, {"type": ["daily"]}, {"type": None},
            {"status": {"value": "enabled"}}, {"status": ["enabled"]}, {"status": True},
            *({"status": status} for status in ("running", "completed", "failed", "cancelled", "timed_out")),
            {"prompt": ""}, {"prompt": "  "}, {"prompt": {}}, {"title": []},
            {"time": "03:30:00"}, {"time": "25:00"}, {"time": {}},
            {"times": "09:00"}, {"times": []}, {"times": [["09:00"]]},
            {"times": ["09:00"]},  # simultaneous time and times
            {"weekdays": [1]}, {"month_days": [1]}, {"interval_seconds": 60},
            {"start_date": []}, {"end_date": True}, {"max_runs": True},
            {"max_runs": 0}, {"max_runs": 1.5},
            {"timeout": True}, {"timeout": 0}, {"timeout": 86401}, {"timeout": 1.5},
            {"no_timeout": "true"}, {"timeout": 60, "no_timeout": True}, {"clear_timeout": True},
            {"user": "bob"}, {"exec_mode": "system"}, {"task_id": "cron_12345678"},
            {"schedule": {"type": "daily"}}, {"typo": True},
        ]
        for change in invalid:
            with self.subTest(change=change):
                response = self.create({**self.base, **change})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertTrue(response.json()["error"]["message"])
        for schedule in (
            {"type": "weekly", "time": "09:00", "weekdays": []},
            {"type": "weekly", "time": "09:00", "weekdays": [True]},
            {"type": "weekly", "time": "09:00", "weekdays": [[1]]},
            {"type": "weekly", "time": "09:00", "weekdays": "1"},
            {"type": "monthly", "time": "09:00", "month_days": [32]},
            {"type": "monthly", "time": "09:00", "month_days": [{"day": 1}]},
            {"type": "daily", "times": [True]},
            {"type": "daily", "times": ["09:00"] * 25},
            {"type": "recurring", "interval_seconds": 59},
            {"type": "recurring", "interval_seconds": True},
        ):
            response = self.create({"title": "Local test", "prompt": "Fixture only", **schedule})
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(CronStore(self.root, "alice").list_tasks(), [])

    def test_once_requires_timezone_and_normalizes_explicit_offsets(self) -> None:
        once = {"title": "Once", "prompt": "Fixture only", "type": "once"}
        for raw in ("2030-01-01T09:00:00", "2030-01-01", "invalid", "", None, {}):
            with self.subTest(raw=raw):
                response = self.create({**once, "next_run_at": raw})
                self.assertEqual(response.status_code, 400, response.text)
        for raw, expected in (
            ("2030-01-01T09:00:00+08:00", "2030-01-01T09:00:00+08:00"),
            ("2030-01-01T01:00:00Z", "2030-01-01T09:00:00+08:00"),
            ("2030-01-01T09:00:00-05:00", "2030-01-01T22:00:00+08:00"),
        ):
            response = self.create({**once, "next_run_at": raw})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["cron_task"]["next_run_at"], expected)

    def test_updates_preserve_terminal_state_and_allow_pause_resume(self) -> None:
        created = self.create({**self.base, "status": "paused"})
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["cron_task"]["task_id"]
        endpoint = f"/api/users/alice/tasks/crons/{task_id}"
        for status in ("enabled", "paused"):
            response = self.request("PUT", endpoint, {"status": status})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["cron_task"]["status"], status)
        for change in ({"status": "completed"}, {"status": ["enabled"]}, {"type": ["once"]}):
            self.assertEqual(self.request("PUT", endpoint, change).status_code, 400)
        response = self.request("PUT", endpoint, {"type": "once", "next_run_at": "2030-01-01T09:00:00"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(CronStore(self.root, "alice").read(task_id)["type"], "daily")
        response = self.request("PUT", endpoint, {"type": "weekly", "weekdays": [1, 5], "times": ["12:30", "20:00"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("time", CronStore(self.root, "alice").read(task_id))
        completed = CronStore(self.root, "alice").create(normalize_task(
            title="Completed", prompt="Fixture only", user="alice",
            type="once", status="completed", next_run_at="",
        ))
        endpoint = f"/api/users/alice/tasks/crons/{completed['task_id']}"
        response = self.request("PUT", endpoint, {"title": "Edited", "status": "completed"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cron_task"]["status"], "completed")
        self.assertEqual(response.json()["cron_task"]["next_run_at"], "")

    def test_api_created_due_task_reaches_scheduler_without_provider_calls(self) -> None:
        response = self.create({
            "title": "Due fixture", "prompt": "Fixture only", "type": "once",
            "next_run_at": "2020-01-01T09:00:00+08:00",
        })
        self.assertEqual(response.status_code, 200, response.text)
        task_id = response.json()["cron_task"]["task_id"]
        with patch("cron.scheduler.execute_cron_task", return_value={"status": "completed"}) as execute:
            self.assertEqual(CronScheduler(self.root).scan_once(), 1)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.kwargs["task_id"], task_id)
        self.assertEqual(execute.call_args.kwargs["user"], "alice")

    def test_timeout_write_modes_preserve_schedule_and_prevent_active_edits(self) -> None:
        response = self.create({**self.base, "timeout": 75})
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()["cron_task"]
        self.assertEqual(task["timeout"], 75)
        endpoint = f"/api/users/alice/tasks/crons/{task['task_id']}"
        for body, expected in (
            ({"title": "Renamed"}, {"timeout": 75}),
            ({"no_timeout": True}, {"no_timeout": True}),
            ({"timeout": 86400}, {"timeout": 86400}),
            ({"clear_timeout": True}, {}),
        ):
            with self.subTest(body=body):
                response = self.request("PUT", endpoint, body)
                self.assertEqual(response.status_code, 200, response.text)
                detail = self.request("GET", endpoint).json()["cron_task"]
                self.assertEqual({key: detail[key] for key in ("timeout", "no_timeout") if key in detail}, expected)
                self.assertEqual(detail["next_run_at"], task["next_run_at"])
        response = self.request("PUT", endpoint, {"no_timeout": True, "clear_timeout": True})
        self.assertEqual(response.status_code, 400, response.text)
        store = CronStore(self.root, "alice")
        store.update(task["task_id"], lambda row: {**row, "status": "running", "attempt_id": "1" * 32})
        self.assertEqual(self.request("PUT", endpoint, {"timeout": 60}).status_code, 409)
        self.assertEqual(self.request("DELETE", endpoint).status_code, 409)
        self.assertEqual(store.read(task["task_id"])["attempt_id"], "1" * 32)

    def test_timed_out_once_requires_new_schedule_to_reenable(self) -> None:
        store = CronStore(self.root, "alice")
        task = store.create(normalize_task(
            title="Timed out", prompt="Fixture only", user="alice", type="once",
            status="timed_out", last_stop_reason="timeout", timeout=10,
        ))
        endpoint = f"/api/users/alice/tasks/crons/{task['task_id']}"
        edited = self.request("PUT", endpoint, {"no_timeout": True})
        self.assertEqual(edited.status_code, 200, edited.text)
        detail = edited.json()["cron_task"]
        self.assertEqual((detail["status"], detail["last_stop_reason"], detail["next_run_at"]),
                         ("timed_out", "timeout", ""))
        self.assertEqual(self.request("PUT", endpoint, {"status": "enabled"}).status_code, 400)
        past = {"status": "enabled", "next_run_at": "2020-01-01T09:00:00+08:00"}
        self.assertEqual(self.request("PUT", endpoint, past).status_code, 400)
        self.assertEqual(store.read(task["task_id"])["status"], "timed_out")
        response = self.request("PUT", endpoint, {"status": "enabled", "next_run_at": "2035-01-01T09:00:00+08:00"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cron_task"]["status"], "enabled")
        self.assertEqual(response.json()["cron_task"]["last_stop_reason"], "timeout")
        self.assertTrue(store.read(task["task_id"])["no_timeout"])

    def test_retry_policy_preserves_schedule_and_rejects_unwritable_fields(self) -> None:
        created = self.create(self.base)
        self.assertEqual(created.status_code, 200, created.text)
        task = created.json()["cron_task"]
        endpoint = f"/api/users/alice/tasks/crons/{task['task_id']}"
        keys = ("retry_max_retries", "retry_initial_seconds", "retry_max_seconds", "retry_on_timeout")
        self.assertEqual(tuple(task[key] for key in keys), (0, 60, 900, False))
        for change in (
            {"retry_max_retries": True}, {"retry_max_retries": 11}, {"retry_max_retries": 1.5},
            {"retry_initial_seconds": 100, "retry_max_seconds": 99},
            {"retry_on_timeout": "false"}, {"retry_on_timeout": None},
            {"attempt_id": "4" * 32}, {"occurrence_id": "1" * 32}, {"last_failure": {}},
        ):
            with self.subTest(change=change):
                response = self.request("PUT", endpoint, change)
                self.assertIn(response.status_code, {400, 422}, response.text)
        policy = dict(zip(keys, (2, 300, 900, True)))
        updated = self.request("PUT", endpoint, {**policy, "start_date": None, "end_date": None})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["cron_task"]["next_run_at"], task["next_run_at"])
        self.assertEqual(self.request("PUT", endpoint, {"timeout": 75}).status_code, 200)
        detail = self.request("GET", endpoint).json()["cron_task"]
        self.assertEqual({key: detail[key] for key in policy}, policy)
        self.assertEqual(detail["next_run_at"], task["next_run_at"])

    def test_waiting_retry_is_visible_and_can_be_cancelled(self) -> None:
        response = self.create({**self.base, "retry_max_retries": 2})
        self.assertEqual(response.status_code, 200, response.text)
        task_id = response.json()["cron_task"]["task_id"]
        endpoint = f"/api/users/alice/tasks/crons/{task_id}"
        with patch("cron.executor.handle_request", side_effect=ProviderError(
            "fixture failure", category="upstream_error", status_code=503,
        )):
            waiting = execute_cron_task(root=self.root, user="alice", task_id=task_id, config={})
        self.assertEqual(waiting["status"], "retry_wait")
        detail = self.request("GET", endpoint).json()["cron_task"]
        self.assertEqual(detail["retry_at"], waiting["retry_at"])
        attempt, = detail["occurrences"][0]["attempts"]
        self.assertEqual((attempt["attempt_id"], attempt["status"], attempt["attempt_status"]),
                         (waiting["attempt_id"], "retry_wait", "failed"))
        self.assertNotIn("error", attempt)
        status = self.request("GET", "/api/users/alice/runtime/status?sections=maintenance")
        self.assertEqual(status.status_code, 200, status.text)
        stats = status.json()["system_cron"]["user_retry_stats"]
        self.assertEqual((stats["sample_size"], stats["retry_attempts"], stats["retry_success_rate"]), (1, 0, None))

        edited = self.request("PUT", endpoint, {
            "title": "Only rename", "time": self.base["time"], "start_date": None, "end_date": None, "timeout": 90,
        })
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["cron_task"]["retry_at"], waiting["retry_at"])
        response = self.request("PUT", endpoint, {"status": "cancelled"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["cancellation_requested"])
        detail = self.request("GET", endpoint).json()["cron_task"]
        self.assertEqual((detail["status"], detail["retry_at"], detail["next_run_at"]), ("cancelled", "", ""))
        self.assertEqual(detail["occurrences"][0]["occurrence_id"], waiting["occurrence_id"])
        self.assertEqual(CronScheduler(self.root).scan_once(), 0)

    def test_edit_pause_and_delete_end_pending_retry_chain(self) -> None:
        store = CronStore(self.root, "alice")
        now = datetime.now(BEIJING)
        context = {"root": str(self.root), "user": "alice"}
        for action in ("strategy", "reschedule", "pause", "delete"):
            with self.subTest(action=action):
                task = store.create(normalize_task(
                    title=action, prompt="test", user="alice", type="once", retry_max_retries=2,
                    next_run_at=(now - timedelta(minutes=10)).isoformat(),
                ))
                task_id = task["task_id"]
                endpoint = f"/api/users/alice/tasks/crons/{task_id}"
                with patch("cron.executor.handle_request", side_effect=ConnectionError("fixture")):
                    waiting = execute_cron_task(root=self.root, user="alice", task_id=task_id, config={})
                self.assertEqual(waiting["status"], "retry_wait")
                if action == "delete":
                    self.assertEqual(self.request("DELETE", endpoint).status_code, 200)
                    self.assertEqual(self.request("GET", endpoint).status_code, 404)
                    continue
                if action == "strategy":
                    value = task_time("update", task_id=task_id, retry_max_retries=1, context=context)["task"]
                else:
                    change = ({"status": "paused"} if action == "pause" else
                              {"next_run_at": (now + timedelta(days=1)).isoformat()})
                    response = self.request("PUT", endpoint, change)
                    self.assertEqual(response.status_code, 200, response.text)
                    value = response.json()["cron_task"]
                self.assertEqual(value["status"], "enabled" if action == "reschedule" else "paused")
                self.assertEqual((value["retry_at"], value["retry_attempts"]), ("", 0))
                self.assertNotIn("occurrence_id", value)
        self.assertEqual(CronScheduler(self.root).scan_once(), 0)
