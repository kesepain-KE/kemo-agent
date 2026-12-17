from __future__ import annotations

import asyncio
import io
import json
import shutil
import stat
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WaitTimeout
from pathlib import Path

import httpx
import pytest
import yaml

from run.extensions import ExpandRuntimeError, invoke_expand
from run.modules import read_manifest
from web.app import create_app
from web.auth import WebAuthConfig
from web.errors import ConflictError, InvalidRequestError, WebServiceError
from web.service import WebRunService
from web.services import module_panels
from web.services.module_import import install_import, preview_import
from web.services.module_panels import module_panel_response, save_module_panel_values
from web.services.module_ui_instances import invoke_bridge, open_instance, static_asset
from web.services.module_workspace import ModuleWorkspaceService, WorkspaceForbidden
from web.services.module_workspace_schema import workspace_declaration


@pytest.fixture
def service(tmp_path: Path) -> ModuleWorkspaceService:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/global_config.yaml").write_text("{}", "utf-8")
    for user in ("alice", "bob"):
        (tmp_path / "users" / user).mkdir(parents=True)
        (tmp_path / "users" / user / "user_config.yaml").write_text("{}", "utf-8")
    for relative, body in (
        ("expand/global/register.py", 'registry.add_expand_root("global", Path(__file__).resolve().parent)'),
        ("expand/share/register.py", 'registry.add_expand_root("shared", Path(__file__).resolve().parent)'),
        ("sense/register.py", "registry.add_perception(Path(__file__).resolve().parent)"),
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("from pathlib import Path\n\ndef register(registry):\n    " + body + "\n", "utf-8")
    return ModuleWorkspaceService(WebRunService(tmp_path))


def make_module(root: Path, *, kind: str = "expand", name: str = "demo", web: bool = True) -> Path:
    target = root / ("expand/global" if kind == "expand" else "sense") / name
    (target / "module").mkdir(parents=True)
    (target / "ui/dist/assets").mkdir(parents=True)
    manifest = {
        "kind": kind, "name": name, "explain": "真实测试模块", "health": "正常",
        "input_open": True, "input_file": "input.md", "control_open": kind == "expand",
        "update_script": "update.py",
    }
    if kind == "expand":
        manifest.update(control_script="control.py", control_entry="README.md")
    (target / "input.md").write_text("真实采集数据", "utf-8")
    (target / "README.md").write_text("# 模块说明", "utf-8")
    (target / "update.py").write_text(
        "from pathlib import Path\nimport json\n"
        "def update():\n"
        " p=Path(__file__).parent\n"
        " (p/'module/status.json').write_text(json.dumps({'health':'updated','private':'secret-status'}))\n"
        " return {'ok':True}\n", "utf-8",
    )
    (target / "control.py").write_text(
        "def execute(command, params, context=None):\n"
        " return {'value':params.get('value'), 'command':command, 'user':context['user']}\n", "utf-8",
    )
    panel = {
        "schema_version": 1, "title": "模块配置", "containers": [
            {"kind": "status", "title": "状态", "source": "module/status.json", "fields": [
                {"key": "health", "label": "健康", "type": "badge"},
                {"key": "private", "label": "密钥", "type": "text", "masked": True},
            ]},
            {"kind": "config", "title": "配置", "values": "module/panel.values.json", "fields": [
                {"key": "name", "label": "名称", "type": "string"},
                {"key": "secret", "label": "密钥", "type": "string", "masked": True},
            ]},
        ],
    }
    (target / "module/panel.json").write_text(json.dumps(panel), "utf-8")
    (target / "module/panel.values.json").write_text('{"name":"before","secret":"private-config"}', "utf-8")
    (target / "module/status.json").write_text('{"health":"ready","private":"private-status"}', "utf-8")
    if web:
        manifest["ui"] = {"workspace": "module/workspace.json"}
        if kind == "sense":
            manifest["ui"]["action_entry"] = "control.py"
        declaration = {
            "schema_version": 1, "default_page": "console",
            "pages": [{"id": "console", "label": "控制台", "type": "web", "entry": "ui/dist/index.html", "permissions": [
                "module.status.read", "module.config.read", "module.config.write", "module.action.invoke",
            ]}],
            "actions": [{"id": "echo", "label": "真实子进程", "handler": "echo", "input_schema": {
                "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"],
            }}],
        }
        (target / "module/workspace.json").write_text(json.dumps(declaration), "utf-8")
        (target / "ui/dist/index.html").write_text('<script type="module" src="./assets/app.js"></script>', "utf-8")
        (target / "ui/dist/assets/app.js").write_text("import '../__kemo__/bridge.js';", "utf-8")
    (target / "module.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True), "utf-8")
    return target


@pytest.mark.parametrize("restore_fails", [False, True])
def test_failed_module_removal_reports_recovery_location(service, monkeypatch, restore_fails):
    target = make_module(service.root, kind="sense")

    def reject_removal(path):
        if restore_fails:
            def reject_restore(*args):
                raise PermissionError("restore blocked")
            scoped.setattr("web.services._io.os.replace", reject_restore)
        raise PermissionError("removal blocked")

    with monkeypatch.context() as scoped:
        scoped.setattr(shutil, "rmtree", reject_removal)
        with pytest.raises(WebServiceError) as caught:
            service.backend.delete_sense_module("alice", "demo")
    if restore_fails:
        saved, = target.parent.glob(".demo.*.deleting")
        assert saved.name in str(caught.value) and not target.exists()
    else:
        saved = target
        assert "感知模块删除失败" in str(caught.value)
    assert (saved / "input.md").read_text("utf-8") == "真实采集数据"


def grant(service: ModuleWorkspaceService, kind: str = "expand", module: str = "demo") -> dict:
    item, _ = service.describe("alice", kind, "global", module)
    service.set_permissions("alice", kind, "global", module, {
        "authorization_revision": item["authorization_revision"],
        "permissions": item["requested_permissions"],
    })
    return open_instance(service, "alice", kind, "global", module, "console")


@pytest.mark.parametrize("kind", ["expand", "sense"])
@pytest.mark.parametrize("web", [False, True])
def test_collection_and_injection_have_separate_pages(service: ModuleWorkspaceService, kind: str, web: bool):
    target = make_module(service.root, kind=kind, web=web)
    data_pages = [
        {"id": "collection", "label": "采集数据", "type": "builtin", "view": "collection"},
        {"id": "injection", "label": "注入数据", "type": "builtin", "view": "injection"},
    ]
    if web:
        path = target / "module/workspace.json"
        declaration = json.loads(path.read_text("utf-8"))
        declaration["pages"].extend(data_pages)
        path.write_text(json.dumps(declaration), "utf-8")
    item = service.inventory("alice", kind)["items"][0]
    assert not item["ui_error"]
    assert [page for page in item["pages"] if page.get("view") in {"collection", "injection"}] == data_pages
    assert all(page.get("view") != "data" for page in item["pages"])
    assert item["collected_markdown"] == "真实采集数据"
    assert item["collected_markdown"] in item["injected_markdown"]
    assert item["injected_markdown"] != item["collected_markdown"]


@pytest.mark.parametrize("kind", ["expand", "sense"])
def test_panel_only_and_bad_workspace_keep_real_module_available(service: ModuleWorkspaceService, kind: str):
    target = make_module(service.root, kind=kind, web=False)
    runtime = {"schema_version": 1, "update": {"status": "failed", "error": {"message": "采集连接失败"}}}
    (target / "_runtime.json").write_text(json.dumps(runtime), "utf-8")
    item = service.inventory("alice", kind)["items"][0]
    assert {page["type"] for page in item["pages"]} == {"builtin", "panel"}
    assert any(page.get("view") == "logs" for page in item["pages"])
    assert item["runtime"] == runtime
    manifest = yaml.safe_load((target / "module.yaml").read_text("utf-8"))
    manifest["ui"] = {"workspace": "module/missing.json"}
    (target / "module.yaml").write_text(yaml.safe_dump(manifest), "utf-8")
    item = service.inventory("alice", kind)["items"][0]
    assert item["valid"] and item["ui_error"]
    assert any(page["type"] == "panel" for page in item["pages"])


@pytest.mark.parametrize("kind", ["expand", "sense"])
def test_bridge_authorizes_real_actions_and_masks_config(service: ModuleWorkspaceService, kind: str):
    make_module(service.root, kind=kind)
    with pytest.raises(WorkspaceForbidden):
        open_instance(service, "alice", kind, "global", "demo", "console")
    instance = grant(service, kind)
    token = instance["nonce"]
    status = invoke_bridge(service, token, {"method": "module.status.get", "params": {"module": "other", "user": "bob"}})
    assert status["result"]["module"]["module"] == "demo"
    assert "private-status" not in json.dumps(status)
    config = invoke_bridge(service, token, {"method": "module.config.get"})["result"]
    assert "private-config" not in json.dumps(config)
    result = invoke_bridge(service, token, {"method": "module.action.invoke", "params": {"action": "echo", "params": {"value": "真实执行"}}})["result"]
    if kind == "expand":
        result = result["result"]
    assert result == {"command": "echo", "value": "真实执行", "user": "alice"}
    with pytest.raises(InvalidRequestError):
        invoke_bridge(service, token, {"method": "module.action.invoke", "params": {"action": "echo", "params": {"value": "x", "shell": "bad"}}})
    with pytest.raises(InvalidRequestError):
        invoke_bridge(service, token, {"method": "module.action.invoke", "params": {"action": "undeclared"}})
    saved = invoke_bridge(service, token, {"method": "module.config.patch", "params": {
        "values": {"name": "after"}, "config_revision": config["config_revision"],
    }})["result"]
    assert saved["saved"]
    assert service.panel("alice", kind, "global", "demo")["panel"]["containers"][0]["data"]["health"] == "updated"
    with pytest.raises(ConflictError):
        invoke_bridge(service, token, {"method": "module.config.patch", "params": {
            "values": {"name": "overwrite"}, "config_revision": config["config_revision"],
        }})


@pytest.mark.parametrize("kind", ["expand", "sense"])
def test_embed_page_uses_declared_action_without_static_assets(service: ModuleWorkspaceService, kind: str):
    target = make_module(service.root, kind=kind, web=False)
    manifest = yaml.safe_load((target / "module.yaml").read_text("utf-8"))
    manifest["ui"] = {"workspace": "module/workspace.json"}
    if kind == "sense":
        manifest["ui"]["action_entry"] = "control.py"
    (target / "module.yaml").write_text(yaml.safe_dump(manifest), "utf-8")
    page = {"id": "console", "label": "本机控制台", "type": "embed", "action": "console_link"}
    (target / "module/workspace.json").write_text(json.dumps({
        "schema_version": 1, "default_page": "console", "pages": [page],
        "actions": [{"id": "console_link", "label": "控制台地址", "handler": "console_link",
                     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}],
    }), "utf-8")
    (target / "control.py").write_text(
        "def execute(command, params, context=None):\n"
        " return {'console_url':'http://127.0.0.1:54321/console', 'user':context['user']}\n", "utf-8",
    )
    inventory = service.inventory("alice", kind)
    item = inventory["items"][0]
    assert inventory["summary"]["invalid"] == 0
    assert item["default_page"] == "console" and page in item["pages"]
    result = service.action("alice", kind, "global", "demo", "console_link", {})
    if kind == "expand":
        result = result["result"]
    assert result == {"console_url": "http://127.0.0.1:54321/console", "user": "alice"}
    with pytest.raises(InvalidRequestError):
        service.action("alice", kind, "global", "demo", "console_link", {"extra": "invalid"})


@pytest.mark.parametrize("action", [None, "missing", "invalid/action"])
def test_embed_page_requires_a_declared_action(service: ModuleWorkspaceService, action):
    target = make_module(service.root)
    path = target / "module/workspace.json"
    declaration = json.loads(path.read_text("utf-8"))
    declaration["pages"] = [{"id": "console", "label": "控制台", "type": "embed", "action": action}]
    path.write_text(json.dumps(declaration), "utf-8")
    item = service.inventory("alice", "expand")["items"][0]
    assert item["valid"] and item["ui_error"]
    assert all(page["type"] != "embed" for page in item["pages"])


def test_health_updates_keep_ui_but_asset_change_and_revoke_invalidate(service: ModuleWorkspaceService):
    target = make_module(service.root)
    token = grant(service)["nonce"]
    manifest = yaml.safe_load((target / "module.yaml").read_text("utf-8"))
    manifest.update(health="异常", recent_update="2026-11-09 12:00:00")
    (target / "module.yaml").write_text(yaml.safe_dump(manifest), "utf-8")
    assert static_asset(service, token, "index.html")[0]
    (target / "ui/dist/assets/app.js").write_text("console.log('updated')", "utf-8")
    with pytest.raises(ConflictError):
        static_asset(service, token, "assets/app.js")
    token = grant(service)["nonce"]
    item, _ = service.describe("alice", "expand", "global", "demo")
    service.set_permissions("alice", "expand", "global", "demo", {"permissions": [], "authorization_revision": item["authorization_revision"]})
    with pytest.raises(Exception, match="关闭|过期"):
        invoke_bridge(service, token, {"method": "module.status.get"})


def test_workspace_reads_do_not_walk_unrelated_module_files(service: ModuleWorkspaceService, monkeypatch: pytest.MonkeyPatch):
    make_module(service.root)

    def unexpected_walk(*args, **kwargs):
        pytest.fail("工作台不应递归读取模块内部的文件清单")

    monkeypatch.setattr("web.services.modules._flat_files", unexpected_walk)
    item = service.inventory("alice", "expand")["items"][0]
    assert item["module"] == "demo" and item["valid"]
    token = grant(service)["nonce"]
    assert static_asset(service, token, "index.html")[0]
    assert invoke_bridge(service, token, {"method": "module.status.get"})["result"]["module"]["module"] == "demo"


@pytest.mark.parametrize("kind", ["expand", "sense"])
def test_instance_requests_validate_only_the_target_ui(
    service: ModuleWorkspaceService, monkeypatch: pytest.MonkeyPatch, kind: str,
):
    target = make_module(service.root, kind=kind)
    make_module(service.root, kind=kind, name="unrelated")
    validated = []

    def validate(spec):
        validated.append(spec.module_dir)
        assert spec.module_dir == target
        return workspace_declaration(spec)

    monkeypatch.setattr("web.services.module_workspace.workspace_declaration", validate)
    token = grant(service, kind)["nonce"]
    assert static_asset(service, token, "index.html")[0]
    status = invoke_bridge(service, token, {"method": "module.status.get"})["result"]
    assert status["collected_markdown"] == "真实采集数据"
    assert status["collected_markdown"] in status["injected_markdown"]
    assert validated and set(validated) == {target}


def test_http_reference_inventory_skips_internal_files(
    service: ModuleWorkspaceService, monkeypatch: pytest.MonkeyPatch,
):
    target = make_module(service.root)
    (target / "operations.md").write_text("## 操作层\n按实际命令执行", "utf-8")
    manifest = yaml.safe_load((target / "module.yaml").read_text("utf-8"))
    manifest["control_entry"] = "operations.md"
    (target / "module.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True), "utf-8")
    app = create_app(root=service.root, service=service.backend)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            complete = await client.get("/api/users/alice/expand")
            assert complete.status_code == 200
            complete_item = complete.json()["expands"][0]["items"][0]
            assert complete_item["files"]

            def unexpected_walk(*args, **kwargs):
                pytest.fail("对话引用不应扫描模块内部文件")

            monkeypatch.setattr("web.services.modules._flat_files", unexpected_walk)
            response = await client.get("/api/users/alice/expand?include_files=false")
            assert response.status_code == 200
            item = response.json()["expands"][0]["items"][0]
            assert item["files"] == []
            assert item["control_file"] == "expand/global/demo/operations.md"
            for key in ("name", "display_name", "description", "valid", "whitelisted", "injected_markdown"):
                assert item[key] == complete_item[key]

    asyncio.run(run())


@pytest.mark.parametrize("endpoint", ["overview", "runtime/status?sections=external"])
def test_page_statistics_do_not_walk_module_dependencies(
    service: ModuleWorkspaceService, monkeypatch: pytest.MonkeyPatch, endpoint: str,
):
    target = make_module(service.root)
    dependencies = target / "node_modules"
    dependencies.mkdir()
    (dependencies / "package.js").write_text("export const value = 1", "utf-8")
    expected = service.backend.expands("alice", include_files=False)
    original_iterdir = Path.iterdir

    def checked_iterdir(path):
        assert path != dependencies, "页面统计不应递归枚举拓展的运行时依赖"
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", checked_iterdir)
    app = create_app(root=service.root, service=service.backend)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.get(f"/api/users/alice/{endpoint}")
            assert response.status_code == 200, response.text
            data = response.json()
            if endpoint == "overview":
                assert data["context_window"]["integrations"]["expands"] == expected["status_summary"]["enabled"]
            else:
                module = next(item for item in data["components"]["expand"] if item["id"] == "global:demo")
                assert module["health"] == "healthy"
                assert module["state"] == "injected"

    asyncio.run(run())


@pytest.mark.parametrize("endpoint", ["expand", "skills"])
def test_inventory_disk_reads_do_not_block_web_requests(
    service: ModuleWorkspaceService, monkeypatch: pytest.MonkeyPatch, endpoint: str,
):
    make_module(service.root)
    app = create_app(root=service.root, service=service.backend)
    started, release = threading.Event(), threading.Event()
    original = getattr(service.backend, "expands" if endpoint == "expand" else "skills")

    def slow_read(*args, **kwargs):
        started.set()
        assert release.wait(3), "目录读取应在工作线程中等待，不得阻塞事件循环"
        return original(*args, **kwargs)

    monkeypatch.setattr(service.backend, "expands" if endpoint == "expand" else "skills", slow_read)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            pending = asyncio.create_task(client.get(f"/api/users/alice/{endpoint}"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                health = await asyncio.wait_for(client.get("/api/health"), timeout=1)
                assert health.status_code == 200 and not pending.done()
            finally:
                release.set()
                response = await pending
            assert response.status_code == 200

    asyncio.run(run())


def _stage_builtin_workspace(service: ModuleWorkspaceService, module: str) -> Path:
    source = Path(__file__).resolve().parents[2] / "expand/global" / module
    target = service.root / "expand/global" / module
    (target / "module").mkdir(parents=True)
    for path in source.glob("*.py"):
        shutil.copy2(path, target / path.name)
    for relative in ("module.yaml", "expand_control.md", "input_data.md", "module/panel.json", "module/workspace.json"):
        shutil.copy2(source / relative, target / relative)
    if (source / "config.example.json").is_file():
        shutil.copy2(source / "config.example.json", target / "config.example.json")
    shutil.copytree(source / "ui/dist", target / "ui/dist")
    return target


def test_builtin_bridge_console_requires_fresh_grant(service: ModuleWorkspaceService):
    _stage_builtin_workspace(service, "kemo_bridge")
    identity = ("alice", "expand", "global", "kemo_bridge")
    item, _ = service.describe(*identity)
    permission = {
        "authorization_revision": item["authorization_revision"], "permissions": item["requested_permissions"],
    }
    # Even a legacy grant with an otherwise valid revision cannot authorize the renamed workspace.
    old_key = "expand:global:kemo_app"
    old_grant = {**permission, "generation": "old-workspace"}
    service.grant_path.write_text(json.dumps({old_key: old_grant}), "utf-8")
    with pytest.raises(WorkspaceForbidden, match="授予插件 UI 权限"):
        open_instance(service, *identity, "dashboard")
    assert json.loads(service.grant_path.read_text("utf-8")) == {old_key: old_grant}
    service.set_permissions(*identity, permission)
    grants = json.loads(service.grant_path.read_text("utf-8"))
    assert grants[old_key] == old_grant
    assert grants["expand:global:kemo_bridge"]["permissions"] == ["module.action.invoke"]
    token = open_instance(service, *identity, "dashboard")["nonce"]
    assert b"./main.js" in static_asset(service, token, "index.html")[0]
    assert b"./__kemo__/bridge.js" in static_asset(service, token, "main.js")[0]
    snapshot = invoke_bridge(service, token, {"method": "module.action.invoke", "params": {
        "action": "bridge_admin", "params": {"operation": "snapshot"},
    }})["result"]
    assert snapshot["instance_uuid"] and snapshot["state"]["bridge_state"] == "未初始化"
    with pytest.raises(InvalidRequestError, match="动作未在 workspace.json 中声明"):
        invoke_bridge(service, token, {"method": "module.action.invoke", "params": {
            "action": "create_peer", "params": {"channel": "device", "bound_user": "alice"},
        }})


@pytest.mark.parametrize("module,action", [
    ("kemo_bridge", "initialize"),
    ("kemo_gateway_status", "initialize"),
    ("kemo_graph", "initialize_config"),
])
def test_builtin_consoles_initialize_local_config_and_preserve_existing_values(
    service: ModuleWorkspaceService, module: str, action: str,
):
    target = _stage_builtin_workspace(service, module)
    item, _ = service.describe("alice", "expand", "global", module)
    assert not item["ui_error"]
    service.set_permissions("alice", "expand", "global", module, {
        "authorization_revision": item["authorization_revision"], "permissions": item["requested_permissions"],
    })
    token = open_instance(service, "alice", "expand", "global", module, "dashboard")["nonce"]

    def initialize():
        if module == "kemo_bridge":
            return service.backend.invoke_expand_panel_action("alice", "global", module, action, {})["result"]
        return invoke_bridge(service, token, {
            "method": "module.action.invoke", "params": {"action": action, "params": {}},
        })["result"]["result"]

    result = initialize()
    assert result["ok"] and result["initialized"]
    if module == "kemo_bridge":
        config_path = target / "config.json"
        config = json.loads(config_path.read_text("utf-8"))
        assert len(config["session_secret"]) >= 32
        assert "token_sha256" not in config and result["configured"]
        assert config["bridge"]["public_url"] is None
        assert config["session_secret"] not in json.dumps(result)
        assert not (target / "_activated.json").exists()
    elif module == "kemo_gateway_status":
        assert not result["active"] and not (target / "gateway_config.json").exists()
        assert json.loads((target / "module/status.json").read_text("utf-8"))["last_checked"] == ""
        config_path = target / "gateway_config.json"
        config = {"base_url": "http://127.0.0.1:54831", "status_token": "private-independent-status-token"}
    else:
        config_path = target / "graph_config.json"
        config = json.loads(config_path.read_text("utf-8"))
        assert result["created"] and config["admin_users"] == ["alice"]
        assert config["libraries"][0]["allowed_users"] == ["alice"]
        config["base_url"] = "http://127.0.0.1:54832/api/v1"
        with pytest.raises(WebServiceError, match="admin_users"):
            service.action("bob", "expand", "global", module, action, {})
    config_path.write_text(json.dumps(config), "utf-8")
    preserved = config_path.read_bytes()
    again = initialize()
    assert again["ok"] and json.loads(config_path.read_text("utf-8")) == config
    if module != "kemo_bridge":
        assert config_path.read_bytes() == preserved
    if module == "kemo_gateway_status":
        assert config["status_token"] not in json.dumps(again)


def test_bridge_panel_uses_real_subprocess_with_production_wait_budget(service: ModuleWorkspaceService, monkeypatch):
    from web.services.module_workspace_actions import invoke_ui_action

    target = _stage_builtin_workspace(service, "kemo_bridge")
    (target / "module/status.json").write_text('{"bridge_state":"在线"}', "utf-8")
    finished = threading.Event()
    observed = []

    def observe(*args, **kwargs):
        try:
            result = invoke_ui_action(*args, **kwargs)
            observed.append(result["bridge_state"])
            return result
        finally:
            finished.set()

    # Observe the real action inside the worker, never pre-read or change the panel deadline.
    monkeypatch.setattr("web.services.module_workspace.invoke_ui_action", observe)
    assert module_panels._STATUS_WAIT_SECONDS == 0.5
    panel = service.panel("alice", "expand", "global", "kemo_bridge")
    status = panel["panel"]["containers"][0]
    assert finished.wait(10)  # Even a cold subprocess must eventually succeed, not just look unavailable.
    assert observed == ["未初始化"]
    assert (status["data"]["bridge_state"], status["data_error"]) in {
        ("未初始化", ""), (None, "实时状态读取失败，请刷新或检查拓展"),
    }


def test_bridge_status_timeout_never_returns_cached_online(service: ModuleWorkspaceService):
    target = _stage_builtin_workspace(service, "kemo_bridge")
    (target / "module/status.json").write_text('{"bridge_state":"在线"}', "utf-8")
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def busy(command):
        calls.append(command)
        entered.set()
        try:
            assert release.wait(10)
            return {"bridge_state": "未初始化"}
        finally:
            finished.set()

    try:
        for _ in range(2):
            panel = module_panel_response(target, "expand", read_status=busy)
            status = panel["panel"]["containers"][0]
            assert status["data"]["bridge_state"] is None and status["data_error"]
            assert entered.wait(2)
        assert len(calls) == 1
    finally:
        release.set()
        assert finished.wait(2)


def test_bridge_management_requires_web_session_and_workspace_permission(service: ModuleWorkspaceService, monkeypatch):
    # Exercise the real subprocess and real panel projection without measuring
    # OS startup against the UI wait budget. The stalled path is tested above.
    live_status = module_panels._live_panel_status

    def ready_status(root, read_status, command):
        result = read_status(command)
        return live_status(root, lambda _: result, command)

    monkeypatch.setattr(module_panels, "_live_panel_status", ready_status)
    target = _stage_builtin_workspace(service, "kemo_bridge")
    (target / "module/status.json").write_text('{"bridge_state":"在线"}', "utf-8")
    app = create_app(service=service.backend, auth_config=WebAuthConfig(access_token="test-web-token"))
    native = "/api/users/alice/expand/global/kemo_bridge/panel/action"
    workspace = "/api/users/alice/module-workspaces/expand/global/kemo_bridge"

    async def run():
        transport = httpx.ASGITransport(app=app, client=("10.66.0.42", 32000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            async def open_dashboard():
                return await client.post(workspace + "/instances", json={"page": "dashboard"})

            assert (await open_dashboard()).status_code == 401
            for path in (native, workspace + "/panel/action"):
                assert (await client.post(path, json={"command": "initialize", "params": {}})).status_code == 401
            assert not (target / "config.json").exists()
            assert (await client.post("/api/auth/token", json={"token": "test-web-token"})).status_code == 200
            for path in (native, workspace + "/panel/action"):
                rejected = await client.post(path, json={"command": "undeclared", "params": {}})
                assert rejected.status_code == 400
            panel = await client.get(workspace + "/panel")
            assert panel.json()["panel"]["containers"][0]["data"]["bridge_state"] == "未初始化"
            assert "访问密钥" not in panel.text
            assert (await open_dashboard()).status_code == 403
            item, _ = service.describe("alice", "expand", "global", "kemo_bridge")
            async def set_permissions(permissions):
                return await client.put(workspace + "/permissions", json={
                    "authorization_revision": item["authorization_revision"], "permissions": permissions,
                })

            assert (await set_permissions(item["requested_permissions"])).status_code == 200
            opened = await open_dashboard()
            assert opened.status_code == 200
            rpc = f"/api/module-ui/instances/{opened.json()['nonce']}/rpc"

            def action(operation, data=None):
                return {"action": "bridge_admin", "params": {"operation": operation, "data": data or {}}}

            async def admin(operation, data=None):
                return await client.post(rpc, json={"method": "module.action.invoke", "params": action(operation, data)})

            assert (await admin("snapshot")).status_code == 200
            assert (await admin("unlock")).status_code == 400
            assert (await client.post(workspace + "/action", json={"action": "start", "params": {}})).status_code == 400
            assert (await admin("set_exposed_user", {"bound_user": "alice"})).status_code == 200
            peer = {"peer_id": "b9ced30a-960c-443f-b31b-f11ee537c177", "label": "对端"}
            created = await admin("create_external", peer)
            assert created.status_code == 200
            key = created.json()["result"]["secret"]
            assert key not in (await admin("snapshot")).text
            copied = await admin("copy_external_key", peer)
            assert copied.status_code == 200 and copied.headers["Cache-Control"] == "no-store"
            assert copied.json()["result"]["clipboard_text"] == key
            blocked = await client.post(workspace + "/action", json=action("copy_external_key", peer))
            assert blocked.status_code == 403 and key not in blocked.text
            await client.post("/api/auth/logout")
            assert (await admin("copy_external_key", peer)).status_code == 401
            assert (await client.post("/api/auth/token", json={"token": "test-web-token"})).status_code == 200
            assert (await set_permissions([])).status_code == 200
            assert (await admin("copy_external_key", peer)).status_code == 404
            reopened = await open_dashboard()
            assert reopened.status_code == 200 and reopened.json()["permissions"] == []
            rpc = f"/api/module-ui/instances/{reopened.json()['nonce']}/rpc"
            assert (await admin("copy_external_key", peer)).status_code == 403

    asyncio.run(run())
    with pytest.raises(ExpandRuntimeError, match="unknown_bridge_command"):
        invoke_expand(root=service.root, user="alice", scope="global", module="kemo_bridge", command="bridge_admin",
                      params={"operation": "snapshot"}, timeout=5)


def test_concurrent_panel_writes_compare_revision_under_lock(service: ModuleWorkspaceService):
    target = make_module(service.root)
    revision = module_panel_response(target, "expand")["config_revision"]
    def save(value: str):
        try:
            return save_module_panel_values(target, "expand", {"name": value}, expected_revision=revision)["config_revision"]
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["one", "two"]))
    assert results.count("conflict") == 1


def test_concurrent_panel_writes_serialize_without_losing_updates(service: ModuleWorkspaceService, monkeypatch):
    target = make_module(service.root)
    writing, release, second_started = threading.Event(), threading.Event(), threading.Event()
    atomic_write = module_panels.atomic_write

    def pause_first(path, data):
        if not writing.is_set():
            writing.set()
            assert release.wait(3)
        atomic_write(path, data)

    def save_second():
        second_started.set()
        return save_module_panel_values(target, "expand", {"secret": "new-secret"})

    monkeypatch.setattr(module_panels, "atomic_write", pause_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(save_module_panel_values, target, "expand", {"name": "first"})
        try:
            assert writing.wait(3)
            second = pool.submit(save_second)
            assert second_started.wait(3)
            with pytest.raises(WaitTimeout):
                second.result(timeout=0.1)
        finally:
            release.set()
        before, after = first.result(timeout=3), second.result(timeout=3)

    stored = json.loads((target / "module/panel.values.json").read_text("utf-8"))
    assert stored == {"name": "first", "secret": "new-secret"}
    assert before["config_revision"] != after["config_revision"]
    assert after["config_revision"] == module_panel_response(target, "expand")["config_revision"]


def test_panel_config_values_and_revision_use_same_snapshot(service: ModuleWorkspaceService, monkeypatch):
    target = make_module(service.root)
    before = module_panel_response(target, "expand")
    values = target / "module/panel.values.json"
    read_bytes = Path.read_bytes
    replaced = False

    def replace_after_read(path):
        nonlocal replaced
        data = read_bytes(path)
        if path == values and not replaced:
            replaced = True
            module_panels.atomic_write(path, b'{"name":"after","secret":"private-config"}')
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    snapshot = module_panel_response(target, "expand")
    assert replaced
    assert snapshot["panel"]["containers"][1]["current_values"] == {"name": "before"}
    assert snapshot["config_revision"] == before["config_revision"]
    with pytest.raises(ConflictError):
        save_module_panel_values(target, "expand", {"name": "stale"}, expected_revision=snapshot["config_revision"])
    assert module_panel_response(target, "expand")["panel"]["containers"][1]["current_values"] == {"name": "after"}


def archive_module(target: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in target.rglob("*"):
            if path.is_file() and not path.name.startswith("."):
                archive.writestr(f"{target.name}/{path.relative_to(target).as_posix()}", path.read_bytes())
    return buffer.getvalue()


def test_import_preview_install_and_update_preserve_runtime(service: ModuleWorkspaceService, tmp_path: Path):
    source = make_module(tmp_path / "package", name="installed")
    data = archive_module(source)
    preview = preview_import(service, "alice", "expand", "user", "installed.zip", data)
    assert preview["permissions"] and preview["entrypoints"] and not preview["updating"]
    result = install_import(service, "alice", preview["import_id"])
    target = service.root / "users/alice/expand/installed"
    assert result["installed"] and target.is_dir()
    (target / ".env").write_text("TOKEN=keep-local\n", "utf-8")
    (target / "module/panel.values.json").write_text('{"name":"keep-local","secret":"keep-secret"}', "utf-8")
    for root in (target, source):
        (root / "data").mkdir()
    (target / "data/record.json").write_text('{"value":"keep-collected"}', "utf-8")
    (source / "data/record.json").write_text('{"value":"package-default"}', "utf-8")
    (source / "ui/dist/assets/app.js").write_text("console.log('new version')", "utf-8")
    preview = preview_import(service, "alice", "expand", "user", "installed.zip", archive_module(source))
    install_import(service, "alice", preview["import_id"])
    assert (target / ".env").read_text("utf-8") == "TOKEN=keep-local\n"
    assert json.loads((target / "module/panel.values.json").read_text("utf-8"))["name"] == "keep-local"
    assert "new version" in (target / "ui/dist/assets/app.js").read_text("utf-8")
    assert json.loads((target / "data/record.json").read_text("utf-8"))["value"] == "keep-collected"


@pytest.mark.parametrize("filename", ["../outside.py", "demo/../../outside.py", "C:/outside.py", "demo/.env"])
def test_import_rejects_unsafe_paths(service: ModuleWorkspaceService, filename: str):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(filename, "bad")
    with pytest.raises(InvalidRequestError):
        preview_import(service, "alice", "expand", "user", "bad.zip", buffer.getvalue())
    assert not (service.root / "outside.py").exists()


def test_import_rejects_symlink_and_ui_rejects_external_schema_ref(service: ModuleWorkspaceService):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("demo/link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    with pytest.raises(InvalidRequestError):
        preview_import(service, "alice", "expand", "user", "bad.zip", buffer.getvalue())
    target = make_module(service.root)
    path = target / "module/workspace.json"
    data = json.loads(path.read_text("utf-8"))
    data["actions"][0]["input_schema"]["properties"]["value"] = {"$ref": "https://external/schema"}
    path.write_text(json.dumps(data), "utf-8")
    with pytest.raises(InvalidRequestError, match="引用"):
        workspace_declaration(read_manifest(target, kind_hint="expand", scope="global"))


def test_http_assets_enforce_csp_and_rpc_requires_instance_auth(service: ModuleWorkspaceService):
    make_module(service.root)
    instance = grant(service)
    app = create_app(root=service.root, service=service.backend)
    app.state.module_workspaces = service
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.get(instance["asset_url"])
            assert response.status_code == 200
            assert "sandbox allow-scripts" in response.headers["content-security-policy"]
            assert "allow-same-origin" not in response.headers["content-security-policy"]
            assert response.headers["access-control-allow-origin"] == "*"
            assert response.headers["cache-control"] == "no-store"
            sdk = await client.get(f"/module-ui/{instance['nonce']}/__kemo__/bridge.js")
            assert sdk.status_code == 200 and "postMessage" in sdk.text
            response = await client.post(f"/api/module-ui/instances/{instance['nonce']}/rpc", json={"method": "module.status.get"})
            assert response.status_code == 200
            disabled = await client.patch("/api/users/alice/expand/global/demo/enabled", json={"enabled": False})
            assert disabled.status_code == 200
            enabled = await client.patch("/api/users/alice/expand/global/demo/enabled", json={"enabled": True})
            assert enabled.status_code == 200
            assert (await client.get(instance["asset_url"])).status_code == 404
            closed = await client.delete(f"/api/module-ui/instances/{instance['nonce']}")
            assert closed.status_code == 200
            assert (await client.get(instance["asset_url"])).status_code == 404
    asyncio.run(run())
