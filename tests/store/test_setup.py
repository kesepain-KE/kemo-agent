"""Two real scheduler turns with a scripted provider, no network or real account."""
import shutil

from provider.protocol.models import Item
from test_market import (ALICE, ROOT, InstallerProvider, KemoResponse, MessageItem, ResponseStatus,
                          ToolCallItem, ToolResultItem, agent_input, archive, digest, dumps, host, market_app, ok, wait_task)


def package(*, corrupt=False):
    guide = b"# Deploy"
    setup = dict(kind="external_deployment", component="demo", guide="docs/SETUP.md",
                 guide_sha256="0" * 64 if corrupt else digest(guide), summary="Local deployment",
                 external_network=False, executes_build=True, starts_service=False, runtime_data_policy="preserve")
    info = dict(schema_version=1, id="demo", name="Demo", version="1.0.0", primary_kind="skill",
                risk="high", supported_scopes=["user"], compatibility=">=2.1", setup=setup,
                questions_schema="questions.json",
                config_targets=[dict(id="label", path="store/data/users/{user}/store_data/demo/config.yaml", key="label")],
                components=[dict(kind="skill", name="demo", scope="user", source="components/demo.zip",
                                 target="users/{user}/user_skills/user_create/demo")])
    questions = dict(type="object", properties={"label": {"type": "string", "x-ui": "text"}})
    return archive({"kemo-package.json": dumps(info), "questions.json": dumps(questions), "components/demo.zip": archive({
        "SKILL.md": "# Demo", "docs/SETUP.md": guide,
        "scripts/healthcheck.py": """print('{"ok":true,"version":"1.0.0","runtime":"ready"}')"""})})


def test_setup_lifecycle(host, monkeypatch):
    http, market, provider, _ = host
    root = market.state.root
    from store.runtime import deployment
    for plugin in set(deployment.TOOLS) - {"store_manage"}:
        shutil.copytree(ROOT / "plugins" / plugin, root / "plugins" / plugin, ignore=shutil.ignore_patterns("__pycache__"))
    def preview(raw):
        return http.post(ALICE + "/packages/local/preview", files={"file": ("demo.zip", raw)})
    assert preview(package(corrupt=True)).status_code == 400
    plan = ok(preview(package()))
    assert plan["setup"]["component"] == "demo"
    req = {"preview_id": plan["preview_id"], "request_id": "deployment", "answers": {"label": "fixture"}}
    assert http.post(ALICE + "/tasks", json=req).json()["error"]["code"] == "setup_consent_required"
    req["authorize_setup"] = True
    assert ok(http.get(ALICE + "/settings"))["enhanced_installer_enabled"] is False
    command = deployment.health_command(market.state, {"target": "users/alice/user_skills/user_create/demo"})
    calls = []
    deployment_inputs = []
    def create(request):
        results = [item for item in request.input if isinstance(item, ToolResultItem)]
        if len(provider.requests) < 3:
            return InstallerProvider.create(provider, request)
        n = len(results)
        if n == 0:
            assert "增强安装助手 · 部署阶段" in request.system_prompt
            deployment_inputs.append(agent_input(request))
        actions = [
            ("store_manage", {"action": "inspect"}),
            ("store_manage", {"action": "complete_setup", "setup_status": "deployed", "setup_stage": "healthcheck", "evidence_ref":"fake"}),
            ("store_manage", {"action": "setup_progress", "setup_stage":"healthcheck"}),
            ("shell", {"command": command, "shell_type": deployment.HEALTH_SHELL}),
            ("store_manage", {"action": "complete_setup", "setup_status": "deployed", "setup_stage": "healthcheck"}),
        ]
        calls.append(str(results[-1])[:650] if results else "begin")
        items: list[Item]
        items = [ToolCallItem(id=f"call_step{n}", call_id=f"callid_proof{n}", name=actions[n][0], arguments=actions[n][1])] if n < len(actions) else [
            MessageItem.text("assistant", '{"summary":"done"}', phase="final_answer")]
        return KemoResponse(request_id=request.request_id, status=ResponseStatus.COMPLETED, model=request.model, output=items)
    monkeypatch.setattr(provider, "create", create)
    key = ok(http.post(ALICE + "/tasks", json=req))["store_task_id"]
    terminal = lambda row: row["status"] not in {"queued","preparing","installing","verifying","deploying","cancelling"}
    task = wait_task(http, key, predicate=terminal)
    assert task["status"] == "succeeded", (task, calls)
    assert task["setup_status"] == "deployed" and task["runtime_status"] == "ready"
    assert "setup_unverified" in calls[2]
    assert ok(http.get(ALICE + "/installations"))["installations"][0]["setup_status"] == "deployed"
    url = ALICE + "/tasks/" + key + "/continue-setup"
    data = {"attempt": 1, "authorize_setup": True}
    ok(http.post(url, json=data))
    assert http.post(url, json=data).status_code == 409
    resumed = wait_task(http, key, predicate=terminal)
    assert resumed["setup_attempt"] == 2 and resumed["setup_status"] == "deployed"
    assert len(provider.requests) == 3
    assert agent_input(provider.requests[0])["answers"] == {"label": "fixture"}
    assert deployment_inputs == [{
        "task": "已确认外部部署；只执行部署阶段，先 inspect。",
        "action": "install", "answers": {}, "sensitive": {},
    }] * 2


def test_setup_crash_after_commit_never_reapplies(host):
    from store.runtime import deployment
    http, market, provider, _ = host
    root, state = market.state.root, market.state
    for plugin in set(deployment.TOOLS) - {"store_manage"}:
        shutil.copytree(ROOT / "plugins" / plugin, root / "plugins" / plugin, ignore=shutil.ignore_patterns("__pycache__"))
    plan = ok(http.post(ALICE + "/packages/local/preview", files={"file": ("demo.zip", package())}))
    key = ok(http.post(ALICE + "/tasks", json={"preview_id": plan["preview_id"], "request_id": "unknown",
                                             "authorize_setup": True}))["store_task_id"]
    wait_task(http, key, predicate=lambda row: row["status"] == "installed_setup_unknown")
    market.queue.close()
    requests = len(provider.requests)
    for phase in ("verifying", "deploying"):
        with state.db(write=True) as db:
            row = market.queue._read_task(state, db, "alice", key)
            row.update(status=phase, setup_status="pending")
            state.save_task(db, row)
        type(market.queue)(state, market.catalog)._recover()
        task = market.queue.public("alice", key)["task"]
        assert task["status"] == "installed_setup_unknown" and not task["can_retry"]
        assert task["install_status"] == "committed"
        assert (root / "users/alice/user_skills/user_create/demo/SKILL.md").is_file()
    assert len(provider.requests) == requests
    response = http.post(ALICE + "/tasks/" + key + "/continue-setup", json={"attempt": 1, "authorize_setup": True})
    assert response.json()["error"]["code"] == "reconcile_required"
    # The worker is stopped, so cancellation lands precisely between the two dispatches.
    with state.db(write=True) as db:
        row = market.queue._read_task(state, db, "alice", key)
        deployment.enqueue(state, db, row)
    cancelled = ok(http.post(ALICE + "/tasks/" + key + "/cancel"))
    assert cancelled["status"] == "installed_setup_cancelled"
    task = market.queue.public("alice", key)["task"]
    assert task["status"] == cancelled["status"] and task["install_status"] == "committed"
    assert task["setup_status"] == "cancelled" and len(provider.requests) == requests
