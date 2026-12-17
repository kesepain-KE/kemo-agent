from __future__ import annotations


import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cli
from events import RunEvent
from run.tasks import PlanStore, normalize_plan


class CLITests(unittest.TestCase):
    def make_root(self, *users: str) -> tempfile.TemporaryDirectory[str]:
        temporary = tempfile.TemporaryDirectory()
        users_dir = Path(temporary.name) / "users"
        users_dir.mkdir()
        (users_dir / "_template").mkdir()
        for user in users:
            (users_dir / user).mkdir()
        self.addCleanup(temporary.cleanup)
        return temporary

    def test_discovers_only_local_user(self) -> None:
        root = Path(self.make_root("kesepain").name)
        self.assertEqual(cli.discover_user(None, root), "kesepain")

    def test_multiple_users_require_explicit_selection(self) -> None:
        root = Path(self.make_root("alice", "bob").name)
        with self.assertRaises(cli.CLIError):
            cli.discover_user(None, root)
        self.assertEqual(cli.discover_user("bob", root), "bob")

    def test_single_prompt_builds_stable_request(self) -> None:
        root = Path(self.make_root("kesepain").name)
        received: list[dict[str, str]] = []

        def handler(request: dict[str, str]) -> str:
            received.append(request)
            return "ok"

        stdout = io.StringIO()
        code = cli.main(
            ["--prompt", "hello", "--source", "cron", "--session", "job-1"],
            handler=handler,
            stdout=stdout,
            stderr=io.StringIO(),
            root=root,
        )

        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "ok\n")
        self.assertEqual(
            received,
            [{"user": "kesepain", "prompt": "hello", "source": "cron", "session_id": "job-1"}],
        )

    def test_stdin_input(self) -> None:
        root = Path(self.make_root("kesepain").name)
        received: list[dict[str, str]] = []

        def handler(request: dict[str, str]) -> str:
            received.append(request)
            return "done"

        code = cli.main(
            ["--stdin"],
            handler=handler,
            stdin=io.StringIO("from pipe\n"),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            root=root,
        )
        self.assertEqual(code, 0)
        self.assertEqual(received[0]["prompt"], "from pipe")

    def test_async_handler_and_json_output(self) -> None:
        root = Path(self.make_root("kesepain").name)

        async def handler(request: dict[str, str]) -> dict[str, object]:
            return {"text": "async ok", "user": request["user"]}

        stdout = io.StringIO()
        code = cli.main(
            ["hello", "world", "--output", "json"],
            handler=handler,
            stdout=stdout,
            stderr=io.StringIO(),
            root=root,
        )

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload, {"text": "async ok", "user": "kesepain"})

    def test_interactive_reuses_session_and_stops(self) -> None:
        root = Path(self.make_root("kesepain").name)
        received: list[dict[str, str]] = []

        def handler(request: dict[str, str]) -> str:
            received.append(request)
            return f"echo:{request['prompt']}"

        stdout = io.StringIO()
        code = cli.main(
            ["--interactive", "--session", "terminal-1"],
            handler=handler,
            stdin=io.StringIO("first\nsecond\n/exit\n"),
            stdout=stdout,
            stderr=io.StringIO(),
            root=root,
        )

        self.assertEqual(code, 0)
        self.assertEqual([item["prompt"] for item in received], ["first", "second"])
        self.assertTrue(all(item["session_id"] == "terminal-1" for item in received))
        self.assertEqual(stdout.getvalue(), "echo:first\necho:second\n")

    def test_interactive_session_commands(self) -> None:
        root = Path(self.make_root("kesepain").name)
        (root / "users" / "kesepain" / "history").mkdir()
        from run.history import reserve_session
        reserve_session(root, "kesepain", "cli", "beta", active_key="cli:kesepain")
        stdout = io.StringIO()
        code = cli.main(
            ["--interactive", "--session", "initial"],
            handler=lambda _: "unused",
            stdin=io.StringIO(
                "/new alpha\n/status\n/clear\n/sessions\n/history\n/use beta\n/status\n/exit\n"
            ),
            stdout=stdout,
            stderr=io.StringIO(),
            root=root,
        )
        self.assertEqual(code, 0)
        value = stdout.getvalue()
        self.assertIn("已新建并切换会话：alpha", value)
        self.assertIn("session=alpha", value)
        self.assertIn("原始历史保留", value)
        self.assertIn("* conv_", value)
        self.assertIn("当前会话暂无历史", value)
        self.assertIn("已切换会话：beta", value)
        self.assertIn("session=beta", value)

    def test_interactive_cron_is_owned_by_each_loop_and_closed_on_exit(self) -> None:
        roots = [Path(self.make_root("kesepain").name) for _ in range(2)]
        if os.name == "nt":
            # Exercise the case-insensitive path alias seen on GitHub Windows.
            roots[1] = Path(str(roots[1]).swapcase())
        outputs = [io.StringIO(), io.StringIO()]

        def inner(_):
            cli.run_interactive(lambda _: "ok", "kesepain", "cli", "inner", "text",
                                io.StringIO("/cron-start\n/cron-stop\n/exit\n"), outputs[1], root=roots[1])
            return "ok"

        workers = [Mock(running=False, fully_stopped=True), Mock(running=False, fully_stopped=True)]
        with patch("cron.scheduler.CronScheduler", side_effect=workers) as scheduler, \
                patch("cron.collector.CollectorSupervisor") as collectors:
            cli.run_interactive(inner, "kesepain", "cli", "outer", "text",
                                io.StringIO("/cron-start\ncall inner\n/exit\n"), outputs[0], root=roots[0])
            self.assertEqual(len(scheduler.call_args_list), len(roots))
            self.assertEqual(len(collectors.call_args_list), len(roots))
            for calls in (scheduler.call_args_list, collectors.call_args_list):
                for call, expected in zip(calls, roots):
                    self.assertTrue(call.args[0].samefile(expected))
            collectors.return_value.stop.assert_called_once_with()
            collectors.return_value.detach.assert_called_once_with()
        for worker in workers:
            worker.stop.assert_called_once_with()
        self.assertFalse(hasattr(cli.run_interactive, "_cron_scheduler"))

    def test_cron_command_failure_keeps_the_interactive_loop_available(self) -> None:
        root = Path(self.make_root("kesepain").name)
        output, errors = io.StringIO(), io.StringIO()
        with patch("cron.scheduler.CronScheduler") as scheduler, patch("cron.collector.CollectorSupervisor") as collector:
            scheduler.return_value.start.side_effect = [RuntimeError("仍在退出"), None]
            scheduler.return_value.running = False
            scheduler.return_value.fully_stopped = True
            collector.return_value.stop.side_effect = [TimeoutError("采集进程尚未完成退出"), None]
            cli.run_interactive(lambda _: "交互仍可用", "kesepain", "cli", "s", "text",
                                io.StringIO("/cron-start\n/cron-start\n/cron-stop\n/cron-start\n/cron-stop\n继续\n/exit\n"),
                                output, stderr=errors, root=root)
        self.assertIn("仍在退出", errors.getvalue())
        self.assertIn("采集进程尚未完成退出", errors.getvalue())
        self.assertIn("采集进程尚未确认停止", output.getvalue())
        self.assertIn("交互仍可用", output.getvalue())
        self.assertEqual(output.getvalue().count("调度器已停止。"), 1)
        self.assertEqual(scheduler.return_value.start.call_count, 2)
        self.assertEqual(collector.return_value.stop.call_count, 2)
        collector.return_value.detach.assert_not_called()

    def test_detach_does_not_stop_a_shared_collector(self) -> None:
        from cron.collector import CollectorSupervisor

        supervisor = CollectorSupervisor(Path(self.make_root("kesepain").name))
        with patch("cron.collector.collector_status") as status, patch("cron.collector._write") as write:
            supervisor.detach()
            status.assert_not_called()
            write.assert_not_called()

    def test_command_close_callbacks_are_explicit_and_not_retained(self) -> None:
        from run.infra import handle_interactive_command
        for label in ("first", "second"):
            root = Path(self.make_root("kesepain").name)
            close = Mock()
            self.assertEqual(handle_interactive_command(
                "/new next", root=root, user="kesepain", source="cli", session_id=label,
                stdout=io.StringIO(), close_session=close,
            ), (True, "next"))
            close.assert_called_once_with(root, "kesepain", "cli", label)

    def test_interactive_memory_commands(self) -> None:
        root = Path(self.make_root("kesepain").name)
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {
                    "provider": {
                        "type": "kemo",
                        "base_url": "http://127.0.0.1:1/v1",
                        "api_key_env": "KEMO_API_KEY",
                        "model": "mock",
                    },
                    "memory": {
                        "tiers": {
                            "seven_days": {"days": 7, "upgrade_threshold": 3, "next": "one_month"},
                            "one_month": {"days": 30, "upgrade_threshold": 10, "next": "half_year"},
                            "half_year": {"days": 180, "upgrade_threshold": 60, "next": None},
                        }
                    },
                }
            ),
            "utf-8",
        )
        (root / "users" / "kesepain" / "user_config.yaml").write_text("{}", "utf-8")
        stdout = io.StringIO()
        code = cli.main(
            ["--interactive"],
            handler=lambda _: "unused",
            stdin=io.StringIO(
                "/remember 用户喜欢川菜\n/memory\n/forget 用户喜欢川菜\n/memory\n/exit\n"
            ),
            stdout=stdout,
            stderr=io.StringIO(),
            root=root,
        )
        self.assertEqual(code, 0)
        value = stdout.getvalue()
        self.assertIn("已保存永久记忆", value)
        self.assertIn("permanent | weight=0 | 用户喜欢川菜", value)
        self.assertIn("已删除 1 条记忆", value)
        self.assertIn("暂无记忆", value)

    def test_plan_approve_executes_an_already_auto_approved_plan(self) -> None:
        root = Path(self.make_root("kesepain").name)
        plan = PlanStore(root, "kesepain").create(
            normalize_plan(
                plan_id="plan_12345678",
                title="自动批准计划",
                description="验证 CLI 兼容",
                user="kesepain",
                source="cli",
                session_id="terminal-1",
                status="approved",
                auto_accept=True,
                steps=[{
                    "step_id": "step_1",
                    "title": "执行",
                    "description": "执行",
                    "critical": True,
                }],
            )
        )
        stdout = io.StringIO()
        with (
            patch("run.tasks.executor.approve_plan") as approve,
            patch(
                "run.tasks.executor.execute_plan",
                return_value=iter([
                    RunEvent(
                        type="done",
                        metadata={"plan_id": plan["plan_id"], "status": "completed"},
                    )
                ]),
            ) as execute,
            patch("run.config.load_config", return_value={}),
        ):
            handled, session_id = cli._interactive_command(
                f"/plan-approve {plan['plan_id']}",
                root=root,
                user="kesepain",
                source="cli",
                session_id="terminal-1",
                stdout=stdout,
            )

        self.assertTrue(handled)
        self.assertEqual(session_id, "terminal-1")
        approve.assert_not_called()
        execute.assert_called_once()
        self.assertIn("进入正式计划执行器", stdout.getvalue())

    def test_handler_failure_returns_nonzero(self) -> None:
        root = Path(self.make_root("kesepain").name)

        def handler(_: dict[str, str]) -> str:
            raise RuntimeError("provider unavailable")

        stderr = io.StringIO()
        code = cli.main(
            ["--prompt", "hello"],
            handler=handler,
            stdout=io.StringIO(),
            stderr=stderr,
            root=root,
        )

        self.assertEqual(code, 1)
        self.assertIn("provider unavailable", stderr.getvalue())

    def test_session_close_hook_runs_after_success_and_failure(self) -> None:
        root = Path(self.make_root("kesepain").name)
        with patch("cli._close_cli_session") as close:
            code = cli.main(
                ["--prompt", "hello", "--source", "cli-test", "--session", "one"],
                handler=lambda _: "ok",
                stdout=io.StringIO(),
                stderr=io.StringIO(),
                root=root,
            )
        self.assertEqual(code, 0)
        close.assert_called_once_with(root.resolve(), "kesepain", "cli-test", "one")

        def fail(_: dict[str, str]) -> str:
            raise RuntimeError("broken")

        with patch("cli._close_cli_session") as close:
            code = cli.main(
                ["--prompt", "hello", "--source", "cli-test", "--session", "two"],
                handler=fail,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
                root=root,
            )
        self.assertEqual(code, 1)
        close.assert_called_once_with(root.resolve(), "kesepain", "cli-test", "two")

    def test_interactive_exit_closes_the_last_selected_session(self) -> None:
        root = Path(self.make_root("kesepain").name)
        with patch(
            "cli._interactive_command",
            side_effect=[(True, "selected-session")],
        ), patch("cli._close_cli_session") as close:
            code = cli.main(
                ["--interactive", "--source", "cli-test", "--session", "initial"],
                handler=lambda _: "ok",
                stdin=io.StringIO("/use selected-session\n/exit\n"),
                stdout=io.StringIO(),
                stderr=io.StringIO(),
                root=root,
            )
        self.assertEqual(code, 0)
        close.assert_called_once_with(
            root.resolve(), "kesepain", "cli-test", "selected-session"
        )

    def test_close_hook_failure_never_changes_cli_exit_code(self) -> None:
        root = Path(self.make_root("kesepain").name)
        with patch(
            "run.history.queue_memory_extraction",
            side_effect=RuntimeError("cleanup failed"),
        ), patch("run.history.close_session") as closed:
            code = cli.main(
                ["--prompt", "hello", "--source", "cli-test", "--session", "one"],
                handler=lambda _: "ok",
                stdout=io.StringIO(),
                stderr=io.StringIO(),
                root=root,
            )
        self.assertEqual(code, 0)
        closed.assert_called_once()

    def test_rejects_conflicting_input_sources(self) -> None:
        root = Path(self.make_root("kesepain").name)
        stderr = io.StringIO()
        code = cli.main(
            ["message", "--prompt", "other"],
            handler=lambda _: "unused",
            stdout=io.StringIO(),
            stderr=stderr,
            root=root,
        )
        self.assertEqual(code, 2)
        self.assertIn("只能选择一种", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
