from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from unittest.mock import Mock
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from web.app import create_app
from web.service import WebRunService
from web.errors import WebServiceError
from run.infra import LogStore
from web.errors import ConflictError, NotFoundError
from web.services.module_workspace import ModuleWorkspaceService, WorkspaceForbidden
from web.services.module_ui_instances import invoke_bridge, open_instance, static_asset


INPUT_SOURCE = '''import threading
_stop = threading.Event()
def start(config, message_buffer, files_dir):
    del config, message_buffer, files_dir
    _stop.wait()
def stop():
    _stop.set()
'''
OUTPUT_SOURCE = '''def send(message):
    del message
    return True
'''
DETECT_SOURCE = '''from datetime import datetime
def check(config, state):
    del config
    return {**state, "schema_version": 1, "health": "healthy", "last_check": datetime.now().astimezone().isoformat(), "error": None}
'''


class WebMessageApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "users" / "alice").mkdir(parents=True)
        (self.root / "users" / "bob").mkdir(parents=True)
        (self.root / "config").mkdir()
        (self.root / "config" / "message_config.json").write_text("{}\n", "utf-8")

    def request(self, method: str, url: str):
        app = create_app(root=self.root, service=WebRunService(self.root))

        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                return await client.request(method, url)

        return asyncio.run(invoke())

    def create_module(self, directory_name: str, user: str, *, healthy: bool = True) -> Path:
        module = self.root / "message" / "out" / directory_name
        (module / "files").mkdir(parents=True)
        (module / "input.py").write_text(INPUT_SOURCE, "utf-8")
        (module / "output.py").write_text(OUTPUT_SOURCE, "utf-8")
        (module / "detect.py").write_text(DETECT_SOURCE, "utf-8")
        (module / "message.md").write_text("", "utf-8")
        (module / "message.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "machine_id": f"machine_{directory_name}",
                    "platform": directory_name,
                    "display_name": f"{directory_name} 适配器",
                    "bound_user": user,
                    "modules": {"input": "input.py", "output": "output.py", "detect": "detect.py"},
                    "capabilities": ["receive_text", "send_text", "receive_file", "send_file"],
                    "allowed_tools": None,
                    "message_buffer": "message.md",
                    "files_dir": "files/",
                },
                ensure_ascii=False,
            ),
            "utf-8",
        )
        LogStore(self.root).write_message_route_state(
            f"machine_{directory_name}",
            user=user,
            platform=directory_name,
            state={
                "schema_version": 1,
                "health": "healthy" if healthy else "dead",
                "last_check": "2026-07-21T12:49:08+08:00",
                "last_message_at": "2026-07-21T12:49:08+08:00",
                "error": None if healthy else "connection failed",
                "latency_ms": 8,
                "messages_received_today": 2,
                "messages_sent_today": 1,
                "input_status": "running",
                "input_restart_count": 0,
            },
        )
        return module

    def test_status_only_returns_bound_modules_with_paths_files_and_parsed_logs(self) -> None:
        alice = self.create_module("alice_bridge", "alice")
        self.create_module("bob_bridge", "bob")
        (alice / "files" / "meeting_notes.docx").write_bytes(b"document")
        today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
        common = {
            "occurred_at": f"{today} 12:49:08",
            "user": "alice",
            "machine_id": "machine_alice_bridge",
            "platform": "alice_bridge",
            "chat_type": "private",
            "chat_id": "chat-1",
            "exchange_id": "exchange-1",
            "source": "runtime/logs.sqlite3",
            "success": True,
        }
        LogStore(self.root).append_message_entries([
            {**common, "direction": "receive", "kind": "text", "content": "请查看会议纪要"},
            {**common, "direction": "receive", "kind": "file", "content": "meeting_notes.docx", "file_path": "message/out/alice_bridge/files/meeting_notes.docx", "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "size": 8},
            {**common, "direction": "send", "kind": "text", "content": "会议纪要已收到。"},
            {**common, "direction": "send", "kind": "file", "content": "summary.pdf", "file_path": "users/alice/download/summary.pdf"},
            {**common, "user": "bob", "direction": "receive", "kind": "text", "content": "other-user-private"},
        ])

        response = self.request("GET", "/api/users/alice/message/status")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["summary"]["total_transports"], 1)
        self.assertEqual(payload["summary"]["connected_transports"], 1)
        self.assertEqual(payload["summary"]["temporary_files"], 1)
        self.assertEqual(payload["summary"]["today_logs"], 4)
        transport = payload["transports"][0]
        self.assertEqual(transport["id"], "alice_bridge")
        self.assertEqual(transport["bound_user"], "alice")
        self.assertEqual(transport["path"], "message/out/alice_bridge")
        self.assertEqual(transport["files_path"], "message/out/alice_bridge/files")
        self.assertEqual(transport["log_path"], "runtime/logs.sqlite3")
        self.assertEqual(transport["temporary_file_count"], 1)
        self.assertEqual(transport["temporary_files"][0]["relative_path"], "meeting_notes.docx")
        self.assertEqual(len(transport["logs"]), 4)
        self.assertEqual({item["exchange_id"] for item in transport["logs"]}, {"exchange-1"})
        self.assertEqual(
            {(item["direction"], item["kind"]) for item in transport["logs"]},
            {("receive", "text"), ("receive", "file"), ("send", "text"), ("send", "file")},
        )
        self.assertNotIn("bob_bridge", response.text)
        self.assertNotIn("other-user-private", response.text)

    def test_files_download_is_confined_to_the_bound_module(self) -> None:
        module = self.create_module("alice_files", "alice")
        self.create_module("bob_files", "bob")
        (module / "files" / "report.txt").write_text("real attachment", "utf-8")
        response = self.request("GET", "/api/users/alice/message/modules/alice_files/files/download?path=report.txt")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.text, "real attachment")
        self.assertIn("attachment;", response.headers["content-disposition"])
        for path in ("../message.json", "../../bob_files/message.json", "C:/Windows/win.ini"):
            response = self.request("GET", f"/api/users/alice/message/modules/alice_files/files/download?path={path}")
            self.assertEqual(response.status_code, 400, response.text)
        response = self.request("GET", "/api/users/alice/message/modules/bob_files/files/download?path=report.txt")
        self.assertEqual(response.status_code, 404, response.text)

    def test_media_preview_reuses_bound_module_and_inline_media_policy(self) -> None:
        alice = self.create_module("alice_files", "alice")
        bob = self.create_module("bob_files", "bob")
        media = b"sample png file"
        for module in (alice, bob):
            (module / "files" / "nested").mkdir()
            (module / "files" / "nested" / "image.png").write_bytes(media)
        (alice / "files" / "note.txt").write_text("text file", "utf-8")
        url = "/api/users/alice/message/modules/alice_files/files/preview"
        response = self.request("GET", f"{url}?path=nested%2Fimage.png")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, media)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertIn("inline;", response.headers["content-disposition"])
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        for path in ("../message.json", "note.txt"):
            response = self.request("GET", f"{url}?path={path}")
            self.assertEqual(response.status_code, 400, response.text)
        denied = self.request("GET", f"{url.replace('alice_files', 'bob_files')}?path=nested%2Fimage.png")
        self.assertEqual(denied.status_code, 404, denied.text)

    def test_message_workspace_reuses_permissions_panels_and_real_actions(self) -> None:
        (self.root / "config" / "global_config.yaml").write_text("{}", "utf-8")
        (self.root / "users" / "alice" / "user_config.yaml").write_text("{}", "utf-8")
        module = self.create_module("custom_ui", "alice")
        (module / "module").mkdir()
        (module / "ui" / "dist").mkdir(parents=True)
        (module / "ui" / "dist" / "index.html").write_text("<h1>module console</h1>", "utf-8")
        (module / "ui_actions.py").write_text(
            "def execute(command, params, context=None):\n"
            " return {'command':command, 'user':context['user'], 'value':params.get('value')}\n", "utf-8",
        )
        (module / "guide.md").write_text("# 消息模块指南", "utf-8")
        config = json.loads((module / "message.json").read_text("utf-8"))
        config["ui"] = {"workspace": "module/workspace.json", "action_entry": "ui_actions.py"}
        (module / "message.json").write_text(json.dumps(config), "utf-8")
        permissions = ["module.status.read", "module.config.read", "module.config.write", "module.action.invoke"]
        (module / "module" / "workspace.json").write_text(json.dumps({
            "schema_version": 1,
            "pages": [
                {"id": "console", "label": "专属控制台", "type": "web", "entry": "ui/dist/index.html", "permissions": permissions},
                {"id": "guide", "label": "指南", "type": "markdown", "source": "guide.md"},
            ],
            "actions": [{"id": "echo", "label": "测试操作", "handler": "echo", "input_schema": {
                "type": "object", "properties": {"value": {"type": "string"}},
            }}],
        }), "utf-8")
        (module / "module" / "panel.json").write_text(json.dumps({
            "schema_version": 1, "title": "消息配置", "containers": [{
                "kind": "config", "title": "连接配置", "values": "module/values.json",
                "fields": [{"key": "host", "type": "string"}, {"key": "token", "type": "string", "masked": True}],
            }],
        }), "utf-8")
        (module / "module" / "values.json").write_text('{"host":"before","token":"private-value"}', "utf-8")
        service = ModuleWorkspaceService(WebRunService(self.root))
        response = self.request("GET", "/api/users/alice/module-workspaces/message")
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["items"][0]
        self.assertEqual(item["module"], "custom_ui")
        self.assertFalse(item["ui_error"])
        self.assertEqual({page["type"] for page in item["pages"]}, {"web", "markdown", "panel", "builtin"})
        with self.assertRaises(NotFoundError):
            service.describe("bob", "message", "user", "custom_ui")
        with self.assertRaises(WorkspaceForbidden):
            open_instance(service, "alice", "message", "user", "custom_ui", "console")
        service.set_permissions("alice", "message", "user", "custom_ui", {
            "authorization_revision": item["authorization_revision"], "permissions": permissions,
        })
        instance = open_instance(service, "alice", "message", "user", "custom_ui", "console")
        token = instance["nonce"]
        self.assertEqual(static_asset(service, token, "index.html")[0], b"<h1>module console</h1>")
        self.assertEqual(service.document("alice", "message", "user", "custom_ui", "guide")["content"], "# 消息模块指南")
        panel = invoke_bridge(service, token, {"method": "module.config.get"})["result"]
        self.assertNotIn("private-value", json.dumps(panel))
        invoke_bridge(service, token, {"method": "module.config.patch", "params": {
            "values": {"host": "after"}, "clear_secrets": [], "config_revision": panel["config_revision"],
        }})
        values = json.loads((module / "module" / "values.json").read_text("utf-8"))
        self.assertEqual(values, {"host": "after", "token": "private-value"})
        with self.assertRaises(ConflictError):
            service.save_config("alice", "message", "user", "custom_ui", {
                "values": {"host": "stale"}, "config_revision": panel["config_revision"],
            })
        result = invoke_bridge(service, token, {"method": "module.action.invoke", "params": {"action": "echo", "params": {"value": "actual"}}})["result"]
        self.assertEqual(result, {"command": "echo", "user": "alice", "value": "actual"})
        service.set_permissions("alice", "message", "user", "custom_ui", {
            "authorization_revision": item["authorization_revision"], "permissions": [],
        })
        with self.assertRaises(NotFoundError):
            invoke_bridge(service, token, {"method": "module.status.get"})
        (module / "module" / "workspace.json").write_text('{"schema_version":99}', "utf-8")
        broken = service.inventory("alice", "message")["items"][0]
        self.assertTrue(broken["valid"])
        self.assertTrue(broken["ui_error"])
        self.assertTrue(any(page["type"] == "panel" for page in broken["pages"]))

    def test_check_connection_updates_state_and_returns_refreshed_transport(self) -> None:
        self.create_module("check_bridge", "alice", healthy=False)
        response = self.request(
            "POST",
            "/api/users/alice/message/modules/check_bridge/check",
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["checked"])
        self.assertEqual(payload["transport"]["connection_status"], "connected")
        state = LogStore(self.root).read_message_route_state("machine_check_bridge")
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["health"], "healthy")
        self.assertIsNone(state["error"])

    def test_runtime_health_error_does_not_run_an_offline_check(self) -> None:
        self.create_module("runtime_denied", "alice", healthy=False)
        store = LogStore(self.root)
        before = store.read_message_route_state("machine_runtime_denied")
        checker = Mock(side_effect=PermissionError("bound user mismatch"))
        service = WebRunService(self.root, message_health_checker=checker)

        with self.assertRaisesRegex(WebServiceError, "bound user mismatch"):
            service.check_message_module("alice", "runtime_denied")

        checker.assert_called_once_with("runtime_denied", "alice")
        self.assertEqual(store.read_message_route_state("machine_runtime_denied"), before)

    def test_delete_rechecks_bound_user_and_removes_only_current_users_module(self) -> None:
        alice = self.create_module("alice_delete", "alice")
        bob = self.create_module("bob_keep", "bob")

        denied = self.request("DELETE", "/api/users/alice/message/modules/bob_keep")
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertTrue(bob.is_dir())

        deleted = self.request("DELETE", "/api/users/alice/message/modules/alice_delete")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        self.assertFalse(alice.exists())
        self.assertTrue(bob.is_dir())

    def test_runtime_callbacks_are_used_for_check_and_safe_removal(self) -> None:
        module = self.create_module("runtime_bridge", "alice")
        calls: list[tuple[str, str, str]] = []

        service = WebRunService(
            self.root,
            message_health_checker=lambda platform, user: (
                calls.append(("check", platform, user))
                or {
                    "schema_version": 1,
                    "health": "healthy",
                    "last_check": "2026-07-21T12:49:08+08:00",
                    "last_message_at": None,
                    "error": None,
                    "latency_ms": 1,
                    "messages_received_today": 0,
                    "messages_sent_today": 0,
                }
            ),
            message_transport_remover=lambda platform, user: calls.append(("delete", platform, user)),
        )
        checked = service.check_message_module("alice", "runtime_bridge")
        self.assertTrue(checked["checked"])
        deleted = service.delete_message_module("alice", "runtime_bridge")
        self.assertTrue(deleted["deleted"])
        self.assertFalse(module.exists())
        self.assertEqual(
            calls,
            [("check", "runtime_bridge", "alice"), ("delete", "runtime_bridge", "alice")],
        )


if __name__ == "__main__":
    unittest.main()
