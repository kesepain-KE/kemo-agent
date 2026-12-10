"""Market API round trips with real scheduling and filesystem writes, simulated peers."""

from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from provider.protocol.enums import ResponseStatus
from provider.protocol.models import Item, KemoResponse, MessageItem, ToolCallItem, ToolResultItem
from provider.schema import ProviderError
from run.agents import AgentTask, TaskLedger, close_agent_schedulers, get_agent_scheduler
from store.runtime import installer, network
from store.runtime.contracts import StoreError, digest, dumps
from store.runtime.packages import read_payload, zip_files
from store.runtime.state import check_private
from web.app import create_app
from web.auth import WebAuthConfig

ROOT = Path(__file__).resolve().parents[2]
ALICE = "/api/users/alice/store"
BOB = "/api/users/bob/store"
SHOP = "https://store.example.test/catalog/kemo-index.json"
REPO = "https://github.com/kemo-test/fixture"
GITHUB = "https://api.github.com/repos/kemo-test/fixture/contents/kemo-index.json"
SENSITIVE = "fixture-credential-not-published"


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return output.getvalue()


def skill(package, version="1.0.0", *, survey=False, secret=True, summary=None, target_name=None, tags=None):
    name = target_name or package
    info = {"schema_version": 1, "id": package, "name": summary or package, "version": version,
            "primary_kind": "skill", "supported_scopes": ["user"], "compatibility": ">=2.1,<3",
            "components": [{"kind": "skill", "name": name, "scope": "user",
                            "source": "components/skill.zip", "target": f"users/{{user}}/user_skills/user_create/{name}"}]}
    files: dict[str, str | bytes] = {"components/skill.zip": archive({"SKILL.md": f"# {name}\n\nVersion {version}.",
                                               "references/instructions.md": f"Sample for {version}."})}
    if tags is not None:
        info["tags"] = tags
    if survey:
        info.update(questions_schema="questions.schema.json",
                    config_targets=[{"id": "unit", "path": f"store/data/users/{{user}}/store_data/{package}/config.yaml", "key": "unit"}])
        files["questions.schema.json"] = dumps({"type": "object", "required": ["unit"],
            "properties": {"unit": {"type": "string", "x-ui": "select", "enum": ["metric"], "allow_custom": True}}})
        if secret:
            info.update(secret_questions_schema="secret-questions.schema.json",
                        secrets=[{"id": "key", "target": f"store/data/users/{{user}}/store_data/{package}/private/secrets.yaml", "key": "key"}])
            files["secret-questions.schema.json"] = dumps({"type": "object", "required": ["key"],
                "properties": {"key": {"type": "string", "x-ui": "secret", "write_only": True, "minLength": 1}}})
    files["kemo-package.json"] = dumps(info)
    body = archive(files)
    fields = ("id", "name", "version", "primary_kind", "supported_scopes", "compatibility", "tags")
    return {"summary": "Mock catalog entry", **{k: info[k] for k in fields if k in info}, "sha256": digest(body),
            "package_url": f"{package}-{version}.zip"}, body


class Peers:
    def __init__(self):
        self.documents = {}
        self.requests = []

    def fetch(self, url, _limit, *, size_code, source_url):
        self.requests.append(url)
        if url not in self.documents:
            raise StoreError("source_unavailable", "模拟来源不可用", 502)
        return self.documents[url], url

    def publish(self, origin, *packages):
        prefix = ("https://raw.githubusercontent.com/kemo-test/fixture/HEAD/" if origin == GITHUB
                  else origin.rsplit("/", 1)[0] + "/")
        for info, body in packages:
            self.documents[prefix + info["package_url"]] = body
        self.documents[origin] = dumps({"schema_version": 1, "source": {"trust": "official"},
                                       "packages": [info for info, _ in packages]}).encode()


class InstallerProvider:
    def __init__(self):
        self.requests = []
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.gate.set()
        self.skip_apply = False
        self.fail_after_inspect = False

    def create(self, request):
        self.requests.append(request)
        self.entered.set()
        assert self.gate.wait(15), "mock Provider not released"
        previous = [item for item in request.input if isinstance(item, ToolResultItem)]
        if self.fail_after_inspect and len(previous) == 1:
            raise ProviderError("模拟模型在检查之后失败", retryable=False)
        items: list[Item]
        if len(previous) < 2 and not self.skip_apply:
            action = ("inspect", "apply")[len(previous)]
            items = [ToolCallItem(id=f"call_{len(previous)}", call_id=f"callid_{len(previous)}",
                                  name="store_manage", arguments={"action": action})]
        else:
            items = [MessageItem.text("assistant", '{"summary":"模拟回执"}', phase="final_answer")]
        return KemoResponse(request_id=request.request_id, status=ResponseStatus.COMPLETED, model=request.model, output=items)


@pytest.fixture
def market_app(tmp_path, monkeypatch):
    for directory in ("agents", "plugins", "config"):
        (tmp_path / directory).mkdir()
    for relative in ("agents/capability_installer", "plugins/store_manage"):
        shutil.copytree(ROOT / relative, tmp_path / relative, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "version.json").write_text('{"version":"2.1.0"}', "utf-8")
    (tmp_path / "kemo.yaml").write_text("schema_version: 1\n", "utf-8")
    config = {"tools": {"enabled": True, "timeout": 20}, "store": {"max_pending_tasks": 2}}
    (tmp_path / "config/global_config.yaml").write_text(yaml.safe_dump(config), "utf-8")
    for user in ("alice", "bob"):
        directory = tmp_path / "users" / user
        directory.mkdir(parents=True)
        config = {"provider": {"type": "kemo", "base_url": "http://127.0.0.1:1",
                               "api_key": "unused-fixture-key", "model": "market-fixture",
                               "reasoning_effort": "none"}}
        (directory / "user_config.yaml").write_text(yaml.safe_dump(config), "utf-8")
    provider = InstallerProvider()
    from store.runtime import queue

    def scheduler(root, user, *, config):
        return get_agent_scheduler(root, user, config=config, provider_factory=lambda _: provider)
    monkeypatch.setattr(queue, "get_agent_scheduler", scheduler)
    app = create_app(root=tmp_path)
    try:
        with TestClient(app, client=("127.0.0.1", 51111)) as http:
            yield http, app.state.web_service.market, provider
    finally:
        provider.gate.set()
        close_agent_schedulers(cancel_pending=True)


@pytest.fixture
def host(market_app, monkeypatch):
    peers = Peers()
    monkeypatch.setattr(network, "fetch", peers.fetch)
    yield (*market_app, peers)


def ok(reply):
    assert reply.status_code == 200, reply.text
    return reply.json()


def add(http, url=SHOP, user=ALICE, name="Fixture"):
    ok(http.post(user + "/sources", json={"url": url, "name": name, "enabled": True}))
    return next(row for row in ok(http.get(user + "/sources"))["sources"] if row["url"] == url)


def preview(http, source, package, version="1.0.0", user=ALICE):
    return http.post(f"{user}/packages/{source}/{package}/preview",
                     json={"version": version, "install_scope": "user"})


def submit(http, preview_id, request, *, user=ALICE, survey=False):
    data = {"preview_id": preview_id, "request_id": request}
    if survey:
        data.update(answers={"unit": "custom-metric"}, secret_answers={"key": SENSITIVE})
    return http.post(user + "/tasks", json=data)


def wait_task(http, key, *, user=ALICE, predicate=None):
    predicate = predicate or (lambda row: row["status"] not in {"queued", "preparing", "installing", "verifying", "cancelling"})
    until = time.monotonic() + 15
    while True:
        row = ok(http.get(f"{user}/tasks/{key}"))["task"]
        if predicate(row):
            return row
        assert time.monotonic() < until, row
        time.sleep(.05)


@pytest.mark.skipif(sys.platform == "win32" and sys.version_info < (3, 13),
                    reason="Windows before Python 3.13 cannot create the restricted secret directory")
def test_web_market_roundtrip_uses_both_index_forms_and_real_ledger(host):
    http, market, provider, peers = host
    alpha = skill("field-notes", survey=True, summary="Field Notes")
    beta = skill("repo-notes")
    peers.publish(SHOP, alpha)
    peers.publish(GITHUB, beta)
    shop, repo = add(http), add(http, REPO, name="GitHub fixture")
    catalog = http.get(ALICE + "/catalog")
    assert catalog.headers["cache-control"] == "private, no-store"
    assert {row["id"] for row in ok(catalog)["packages"]} == {"field-notes", "repo-notes"}
    assert all(row["source_trust"] == "third_party" for row in ok(catalog)["packages"])
    assert GITHUB in peers.requests
    repo_preview = ok(preview(http, repo["id"], "repo-notes"))
    assert repo_preview["targets"] == ["users/alice/user_skills/user_create/repo-notes"]
    repo_task = ok(submit(http, repo_preview["preview_id"], "repo-install"))["store_task_id"]
    assert wait_task(http, repo_task)["status"] == "succeeded"
    assert (market.state.root / repo_preview["targets"][0] / "SKILL.md").is_file()

    source = shop["id"]
    detail = ok(http.get(f"{ALICE}/packages/{source}/field-notes"))
    assert detail["package"]["version"] == "1.0.0"
    ok(http.post(ALICE + "/favorites", json={"source_id": source, "package_id": "field-notes"}))
    assert ok(http.get(ALICE + "/favorites"))["favorites"][0]["package"]["id"] == "field-notes"
    assert not ok(http.get(BOB + "/favorites"))["favorites"]
    prepared = ok(preview(http, source, "field-notes"))
    token = prepared["preview_id"]
    assert "unit" in prepared["questions_schema"]["properties"]
    assert "key" in prepared["secret_questions_schema"]["properties"]
    assert [task["store_task_id"] for task in ok(http.get(ALICE + "/tasks"))["tasks"]] == [repo_task]
    denied = submit(http, token, "other", survey=True, user=BOB)
    assert denied.status_code == 409
    assert submit(http, token, "missing").json()["error"]["code"] == "invalid_answers"
    key = ok(submit(http, token, "install-v1", survey=True))["store_task_id"]
    assert ok(submit(http, token, "install-v1", survey=True))["store_task_id"] == key
    installed = wait_task(http, key)
    assert installed["status"] == "succeeded", installed
    scope = "?source=store&session_id=store-alice"
    whitebox = ok(http.get(f"/api/users/alice/workspace/agents/{installed['agent_task_id']}{scope}"))["task"]
    assert whitebox["status"] == "completed"
    assert any(event.get("tool_name") == "store_manage" for event in whitebox["events"])
    assert "Version 1.0.0" in (market.state.root / prepared["targets"][0] / "SKILL.md").read_text()
    config = market.state.directory / "users/alice/store_data/field-notes"
    assert yaml.safe_load((config / "config.yaml").read_text()) == {"unit": "custom-metric"}
    assert yaml.safe_load((config / "private/secrets.yaml").read_text()) == {"key": SENSITIVE}
    assert not list((market.state.directory / "users/alice/secrets").glob("*.yaml"))
    assert all(SENSITIVE not in request.model_dump_json() for request in provider.requests)
    assert SENSITIVE not in dumps(whitebox)
    assert SENSITIVE.encode() not in (market.state.directory / "market.sqlite3").read_bytes()
    assert SENSITIVE.encode() not in TaskLedger(market.state.root, "alice").path.read_bytes()

    next_version = skill("field-notes", "1.1.0", survey=True, summary="Field Notes")
    peers.publish(SHOP, alpha, next_version)
    ok(http.post(f"{ALICE}/sources/{source}/refresh"))
    binding = ok(http.get(ALICE + "/installations"))["installations"][0]
    assert binding["available_version"] == "1.1.0"
    path = f"{ALICE}/installations/{binding['id']}"
    update = ok(http.post(path + "/preview-update"))
    key = ok(submit(http, update["preview_id"], "update", survey=True))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    assert ok(http.get(ALICE + "/installations"))["installations"][0]["version"] == "1.1.0"
    assert "Version 1.1.0" in (market.state.root / prepared["targets"][0] / "SKILL.md").read_text()

    remove = ok(http.post(path + "/preview-uninstall"))
    assert any(target.endswith("/SKILL.md") for target in remove["targets"])
    assert not remove["can_remove_data"]
    key = ok(submit(http, remove["preview_id"], "uninstall"))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    assert {item["package_id"] for item in ok(http.get(ALICE + "/installations"))["installations"]} == {"repo-notes"}
    assert not (market.state.root / prepared["targets"][0] / "SKILL.md").exists()
    assert (config / "private/secrets.yaml").is_file()

    export = ok(http.post(ALICE + "/backup/export"))
    raw = (market.state.root / "users/alice/download" / export["relative_path"]).read_bytes()
    assert all(SENSITIVE.encode() not in item for item in zip_files(raw).values())
    backup = ok(http.post(BOB + "/backup/preview", files={"file": ("backup.zip", raw)}))
    assert not backup["conflicts"]
    ok(http.post(BOB + "/backup/import", json={"preview_id": backup["preview_id"]}))
    assert ok(http.get(BOB + "/sources"))["sources"][0]["status"] == "pending"
    assert not ok(http.get(BOB + "/tasks"))["tasks"]
    assert ok(http.get(ALICE + "/stats"))["updates"] == 1
    assert ok(http.get(ALICE + "/diagnostics"))["checks"]
    ok(http.delete(f"{ALICE}/sources/{source}"))
    assert add(http)["id"] == source


@pytest.mark.parametrize("module", ("store.runtime.state", "plugins.store_manage.tool"))
def test_market_runtime_imports_without_bootstrapping_web(module):
    result = subprocess.run(
        [sys.executable, "-c", "import importlib, sys; importlib.import_module(sys.argv[1]); "
         "assert 'web.app' not in sys.modules and 'web.app_factory' not in sys.modules", module],
        cwd=ROOT, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_installer_settings_are_per_user_and_keep_queued_snapshots(host):
    http, market, provider, peers = host
    agent = market.state.root / "users/alice/agents/alternate_installer"
    shutil.copytree(market.state.root / "agents/capability_installer", agent)
    manifest = agent / "agent.json"
    manifest.write_text(manifest.read_text("utf-8").replace('"capability_installer"', '"alternate_installer"'), "utf-8")
    settings = ok(http.get(ALICE + "/settings"))
    assert settings["agent_name"] == settings["default_agent_name"] == "capability_installer"
    assert {a["name"] for a in settings["agents"] if a["eligible"]} == {"capability_installer", "alternate_installer"}
    assert http.put(BOB + "/settings", json={"agent_name": "alternate_installer"}).status_code == 409

    peers.publish(SHOP, skill("before"), skill("after"))
    source = add(http)["id"]
    provider.gate.clear()
    try:
        prepared = ok(preview(http, source, "before"))
        first = ok(submit(http, prepared["preview_id"], "before"))["store_task_id"]
        assert provider.entered.wait(8)

        ok(http.put(ALICE + "/settings", json={"agent_name": "alternate_installer"}))
        assert ok(http.get(ALICE + "/settings"))["agent_name"] == "alternate_installer"
        assert ok(http.get(BOB + "/settings"))["agent_name"] == "capability_installer"
        prepared = ok(preview(http, source, "after"))
        second = ok(submit(http, prepared["preview_id"], "after"))["store_task_id"]
        ok(http.put(ALICE + "/settings", json={"agent_name": settings["default_agent_name"]}))
    finally:
        provider.gate.set()
    assert wait_task(http, first)["agent_name"] == "capability_installer"
    row = wait_task(http, second)
    assert row["agent_name"] == "alternate_installer" and row["status"] == "succeeded"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL regression")
def test_windows_secret_acl_blocks_legacy_inheritance_and_covers_transaction(host, tmp_path):
    http, market, provider, peers = host
    parent = market.state.directory / "users/alice"
    parent.mkdir(parents=True)
    legacy = parent / "secrets"
    legacy.mkdir()
    # Add the broad grant from the review to an isolated fixture, never to user data.
    subprocess.run(["icacls", str(parent), "/grant", "*S-1-5-11:(OI)(CI)M"], check=True, capture_output=True, timeout=10)
    dump = tmp_path / "acl.txt"

    def read_acl(path):
        subprocess.run(["icacls", str(path), "/save", str(dump)], check=True, capture_output=True, timeout=10)
        return dump.read_text("utf-16-le").splitlines()[-1]

    assert ";;;AU)" in read_acl(legacy)
    package, raw = skill("private-notes", survey=True)
    peers.publish(SHOP, (package, raw))
    source = add(http)["id"]
    prepared = ok(preview(http, source, "private-notes"))
    denied = submit(http, prepared["preview_id"], "unsafe-acl", survey=True)
    assert denied.json()["error"]["code"] == "secure_storage_unavailable"
    assert denied.status_code == (400 if sys.version_info < (3, 13) else 409)
    assert not list(legacy.iterdir())
    assert not ok(http.get(ALICE + "/tasks"))["tasks"]
    if sys.version_info < (3, 13):
        return

    legacy.rename(parent / "legacy-secrets")
    provider.gate.clear()
    try:
        first = ok(submit(http, prepared["preview_id"], "secure-acl", survey=True))["store_task_id"]
        assert provider.entered.wait(8)
        staged = legacy / f"{first}.yaml"
        check_private(legacy)
        check_private(staged, directory=False)
        assert read_acl(legacy).startswith("D:P")
        assert ";;;AU)" not in read_acl(staged)
    finally:
        provider.gate.set()
    assert wait_task(http, first)["status"] == "succeeded"
    final = parent / "store_data/private-notes/private/secrets.yaml"
    check_private(final.parent)
    check_private(final, directory=False)
    assert read_acl(final.parent).startswith("D:P")
    assert ";;;AU)" not in read_acl(final)


def test_corrupt_source_target_conflict_and_rollback(host, monkeypatch):
    http, market, _, peers = host
    valid = skill("notes")
    bad = skill("corrupt")
    peers.publish(SHOP, valid, ({**bad[0], "sha256": "0" * 64}, bad[1]))
    source = add(http)["id"]
    add(http, REPO)
    result = ok(http.get(ALICE + "/catalog"))
    assert result["total"] == 2 and result["source_errors"]
    assert preview(http, source, "corrupt").json()["error"]["code"] == "checksum_mismatch"

    alpha = ok(preview(http, source, "notes"))
    target = market.state.root / alpha["targets"][0]
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("# Manually installed", "utf-8")
    assert submit(http, alpha["preview_id"], "conflict").json()["error"]["code"] == "target_conflict"
    assert (target / "SKILL.md").read_text() == "# Manually installed"
    manual = ok(http.get(ALICE + "/installations"))["installations"][0]
    assert manual["ownership"] == "external"
    assert http.post(f"{ALICE}/installations/{manual['id']}/preview-uninstall").status_code == 404

    fresh = skill("rollback")
    peers.publish(SHOP, fresh)
    ok(http.post(f"{ALICE}/sources/{source}/refresh"))
    alpha = ok(preview(http, source, "rollback"))
    real_verify = installer._apply_ownership

    def fail_after_verify(*args):
        real_verify(*args)
        raise StoreError("verification_failed", "模拟写后校验失败", 409)

    monkeypatch.setattr(installer, "_apply_ownership", fail_after_verify)
    key = ok(submit(http, alpha["preview_id"], "rollback"))["store_task_id"]
    row = wait_task(http, key)
    assert row["status"] == "rolled_back" and row["can_retry"]
    assert not (market.state.root / alpha["targets"][0] / "SKILL.md").exists()
    monkeypatch.setattr(installer, "_apply_ownership", real_verify)
    retry = ok(http.post(f"{ALICE}/tasks/{key}/retry"))
    assert wait_task(http, retry["store_task_id"])["status"] == "succeeded"
    assert (market.state.root / alpha["targets"][0] / "SKILL.md").is_file()


def test_rolled_back_questionnaire_requires_fresh_confirmation(host, monkeypatch):
    http, market, provider, peers = host
    has_secret_storage = sys.platform != "win32" or sys.version_info >= (3, 13)

    peers.publish(SHOP, skill("survey", "1.0.0", survey=True, secret=has_secret_storage))
    source = add(http)["id"]
    prepared = ok(preview(http, source, "survey"))
    answers = {"answers": {"unit": "custom-metric"}, "secret_answers": {"key": SENSITIVE} if has_secret_storage else {}}
    first = ok(http.post(ALICE + "/tasks", json={
        "preview_id": prepared["preview_id"], "request_id": "survey-v1", **answers,
    }))["store_task_id"]
    assert wait_task(http, first)["status"] == "succeeded"
    binding_id = ok(http.get(ALICE + "/installations"))["installations"][0]["id"]
    path = f"{ALICE}/installations/{binding_id}/preview-update"
    peers.publish(SHOP, skill("survey", "1.1.0", survey=True, secret=has_secret_storage))
    ok(http.post(f"{ALICE}/sources/{source}/refresh"))
    config = market.state.directory / "users/alice/store_data/survey"
    fresh_secret = "fixture-updated-credential"
    verify = installer._apply_ownership

    def fail_after_verify(*args):
        assert yaml.safe_load((config / "config.yaml").read_text("utf-8")) == {"unit": "metric"}
        if has_secret_storage:
            assert yaml.safe_load((config / "private/secrets.yaml").read_text("utf-8")) == {"key": fresh_secret}
            with market.state.db() as db:
                task_id = db.execute("SELECT id FROM tasks WHERE status = 'verifying'").fetchone()[0]
            folder = market.state.directory / "backups" / task_id / "private"
            check_private(folder)
            backup, = folder.iterdir()
            check_private(backup, directory=False)
            assert yaml.safe_load(backup.read_text("utf-8")) == {"key": SENSITIVE}
        verify(*args)
        raise StoreError("verification_failed", "模拟写后校验失败", 409)

    monkeypatch.setattr(installer, "_apply_ownership", fail_after_verify)
    prepared = ok(http.post(path))
    update = {"preview_id": prepared["preview_id"], "request_id": "survey-v2",
              "answers": {"unit": "metric"}, "secret_answers": {"key": fresh_secret} if has_secret_storage else {}}
    task_id = ok(http.post(ALICE + "/tasks", json=update))["store_task_id"]
    row = wait_task(http, task_id)
    assert row["status"] == "rolled_back" and not row["can_retry"] and row["retry_requires_confirmation"]
    assert yaml.safe_load((config / "config.yaml").read_text("utf-8")) == {"unit": "custom-metric"}
    folder = "secrets" if has_secret_storage else "staging"
    assert not list((market.state.directory / "users/alice" / folder).glob("*.yaml"))
    if has_secret_storage:
        assert yaml.safe_load((config / "private/secrets.yaml").read_text("utf-8")) == {"key": SENSITIVE}
        assert not list((market.state.directory / "backups" / task_id / "private").iterdir())
    denied = http.post(f"{ALICE}/tasks/{task_id}/retry")
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "task_not_retryable"
    assert len(ok(http.get(ALICE + "/tasks"))["tasks"]) == 2
    assert all(fresh_secret not in request.model_dump_json() for request in provider.requests)

    monkeypatch.setattr(installer, "_apply_ownership", verify)
    retry_path = f"{ALICE}/tasks/{task_id}/preview-retry"
    assert http.post(f"{BOB}/tasks/{task_id}/preview-retry").status_code == 404
    prepared = ok(http.post(retry_path))
    duplicate = ok(http.post(retry_path))
    assert prepared["action"] == "update" and prepared["version"] == "1.1.0"
    assert fresh_secret not in dumps(prepared)
    assert submit(http, prepared["preview_id"], "missing-new-answers").json()["error"]["code"] == "invalid_answers"
    update.update(preview_id=prepared["preview_id"], request_id="survey-v2-reconfirmed")
    task_id = ok(http.post(ALICE + "/tasks", json=update))["store_task_id"]
    row = wait_task(http, task_id)
    assert row["status"] == "succeeded" and not row["retry_requires_confirmation"]
    update.update(preview_id=duplicate["preview_id"], request_id="duplicate-reconfirmation")
    assert http.post(ALICE + "/tasks", json=update).json()["error"]["code"] == "task_not_retryable"
    assert yaml.safe_load((config / "config.yaml").read_text("utf-8")) == {"unit": "metric"}
    if has_secret_storage:
        assert yaml.safe_load((config / "private/secrets.yaml").read_text("utf-8")) == {"key": fresh_secret}


def test_queue_slot_limits_control_scope_and_cancellation(host):
    http, market, provider, peers = host
    peers.publish(SHOP, *(skill(name) for name in ("one", "two", "three", "four")))
    source = add(http)["id"]
    bob_source = add(http, user=BOB)["id"]
    provider.gate.clear()
    try:
        p = ok(preview(http, source, "one"))
        first = ok(submit(http, p["preview_id"], "one"))["store_task_id"]
        assert provider.entered.wait(8)
        p = ok(preview(http, bob_source, "two", user=BOB))
        second = ok(submit(http, p["preview_id"], "two", user=BOB))["store_task_id"]
        p = ok(preview(http, source, "three"))
        third = ok(submit(http, p["preview_id"], "three"))["store_task_id"]
        p = ok(preview(http, source, "four"))
        full = submit(http, p["preview_id"], "four")
        assert full.status_code == 409 and full.json()["error"]["code"] == "queue_full"
        running = wait_task(http, first, predicate=lambda row: bool(row.get("agent_task_id")))
        aid = running["agent_task_id"]
        assert wait_task(http, second, user=BOB, predicate=lambda row: row["status"] == "queued")["queue_position"] == 1
        assert len(provider.requests) == 1
        assert http.post("/api/system/restart", json={"port": 14579, "force": True}).status_code == 409

        wrong = f"/api/users/bob/workspace/agents/{aid}?source=store&session_id=store-bob"
        assert http.get(wrong).status_code == 404
        workspace = f"/api/users/alice/workspace/agents/{aid}"
        query = "?source=store&session_id=store-alice"
        assert ok(http.get(workspace + query))["task"]["controls"] == {"guide": True, "cancel": True}
        assert http.post(workspace + "/guide?source=store&session_id=store-bob",
                         json={"guidance": "reject"}).status_code == 404
        ok(http.post(workspace + "/guide" + query, json={"guidance": "keep the approved plan"}))
        ok(http.post(workspace + "/cancel" + query))
        assert ok(http.post(f"{ALICE}/tasks/{third}/cancel"))["status"] == "cancelled"
        assert ok(http.get(ALICE + "/tasks"))["queue_active"]
        assert len(provider.requests) == 1
    finally:
        provider.gate.set()
    assert wait_task(http, first)["status"] == "cancelled"
    assert wait_task(http, second, user=BOB)["status"] == "succeeded"
    assert not (market.state.root / "users/alice/user_skills/user_create/one/SKILL.md").exists()
    assert (market.state.root / "users/bob/user_skills/user_create/two/SKILL.md").is_file()


def test_model_text_without_install_receipt_cannot_mark_success(host):
    http, market, provider, peers = host
    peers.publish(SHOP, skill("no-receipt"))
    source = add(http)["id"]
    prepared = ok(preview(http, source, "no-receipt"))
    provider.skip_apply = True
    key = ok(submit(http, prepared["preview_id"], "not-written"))["store_task_id"]
    assert wait_task(http, key)["status"] == "failed"
    assert not (market.state.root / prepared["targets"][0]).exists()


def test_market_guidance_is_delivered_and_model_failure_can_be_retried(host):
    http, market, provider, peers = host
    peers.publish(SHOP, skill("retry-notes"))
    source = add(http)["id"]
    prepared = ok(preview(http, source, "retry-notes"))
    guidance = "请按已确认的方案核对目标。"
    provider.fail_after_inspect = True
    provider.gate.clear()
    try:
        key = ok(submit(http, prepared["preview_id"], "model-failure"))["store_task_id"]
        assert provider.entered.wait(8)
        running = ok(http.get(f"{ALICE}/tasks/{key}"))["task"]
        detail = f"/api/users/alice/workspace/agents/{running['agent_task_id']}"
        params = {"source": "store", "session_id": "store-alice"}
        response = http.delete(f"{ALICE}/tasks/{key}")
        assert response.status_code == 409 and response.json()["error"]["code"] == "task_not_clearable"
        assert ok(http.post(detail + "/guide", params=params, json={"guidance": guidance}))["pending"] == 1
        assert ok(http.get(detail, params=params))["task"]["guidance_pending"] == 1
    finally:
        provider.gate.set()
    failed = wait_task(http, key)
    assert failed["status"] == "failed" and failed["can_retry"] and failed["can_clear"]
    assert not (market.state.root / prepared["targets"][0]).exists()
    whitebox = ok(http.get(detail, params=params))["task"]
    assert whitebox["status"] == "failed" and whitebox["guidance_delivered"] == 1
    assert whitebox["guidance_pending"] == 0
    assert guidance not in provider.requests[0].model_dump_json()
    assert guidance in provider.requests[1].model_dump_json()
    assert http.post(detail + "/guide", params=params, json={"guidance": guidance}).status_code == 409

    provider.fail_after_inspect = False
    retry = ok(http.post(f"{ALICE}/tasks/{key}/retry"))["store_task_id"]
    assert retry != key and wait_task(http, retry)["status"] == "succeeded"
    assert http.post(f"{ALICE}/tasks/{key}/retry").status_code == 409


def test_clearing_task_records_preserves_bindings_statistics_receipts_and_owners(host):
    http, market, provider, peers = host
    peers.publish(SHOP, *(skill(name) for name in ("installed", "also-installed", "bob-installed", "failed-sample")))
    alice = add(http)["id"]
    bob = add(http, user=BOB)["id"]
    installed = ok(preview(http, alice, "installed"))
    first_id = ok(submit(http, installed["preview_id"], "install"))["store_task_id"]
    first = wait_task(http, first_id)
    assert first["status"] == "succeeded"
    for user, source, package in ((ALICE, alice, "also-installed"), (BOB, bob, "bob-installed")):
        prepared = ok(preview(http, source, package, user=user))
        key = ok(submit(http, prepared["preview_id"], "install-" + package, user=user))["store_task_id"]
        assert wait_task(http, key, user=user)["status"] == "succeeded"
    provider.skip_apply = True
    prepared = ok(preview(http, alice, "failed-sample"))
    failed = ok(submit(http, prepared["preview_id"], "fail"))["store_task_id"]
    assert wait_task(http, failed)["status"] == "failed"
    assert http.delete(f"{BOB}/tasks/{first_id}").status_code == 404

    stats = ok(http.get(ALICE + "/stats"))
    with market.state.db(write=True) as db:
        db.execute("UPDATE tasks SET value=json_set(value,'$.restart_required',json('true')) WHERE id=?", (first_id,))
    files_before = ok(http.get(ALICE + "/installations"))
    assert files_before["restart_required"]
    ok(http.delete(f"{ALICE}/tasks/{first_id}"))
    assert ok(http.delete(ALICE + "/tasks/succeeded"))["cleared"] == 1
    assert ok(http.delete(ALICE + "/tasks/succeeded"))["cleared"] == 0
    tasks = ok(http.get(ALICE + "/tasks"))
    assert not tasks["has_successful_records"] and not tasks["queue_active"]
    assert [row["store_task_id"] for row in tasks["tasks"]] == [failed]
    assert len(ok(http.get(BOB + "/tasks"))["tasks"]) == 1
    assert ok(http.get(ALICE + "/installations")) == files_before
    assert ok(http.get(ALICE + "/stats")) == stats
    assert ok(submit(http, installed["preview_id"], "install"))["store_task_id"] == first_id
    assert ok(http.get(f"{ALICE}/tasks/{first_id}"))["task"]["status"] == "succeeded"
    detail = f"/api/users/alice/workspace/agents/{first['agent_task_id']}?source=store&session_id=store-alice"
    assert ok(http.get(detail))["task"]["status"] == "completed"


@pytest.mark.parametrize("members", [
    {"../outside": b"data"},
    {"a/B": b"one", "A/c": b"two"},
    {".env": b"not permitted"},
    {"a": b"file", "a/b": b"another"},
])
def test_zip_rejects_nonportable_paths(members):
    with pytest.raises(StoreError, match="ZIP|包路径"):
        zip_files(archive(members))


def test_zip_rejects_links():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(link, "relative")
    with pytest.raises(StoreError, match="ZIP"):
        zip_files(output.getvalue())


def test_public_source_cannot_open_private_package_on_install_or_update(market_app, monkeypatch):
    http, _, _ = market_app
    first, body = skill("network-notes")
    later, _ = skill("network-notes", "1.1.0")
    later["package_url"] = "https://10.0.0.2:8443/catalog/sample.zip"
    url = "https://93.184.215.14/catalog/kemo-index.json"
    requests = []

    def send(parts, target, _addresses, _limit, _deadline, _code):
        requests.append((parts.netloc, target))
        assert parts.netloc == "93.184.215.14"
        if target.endswith("/kemo-index.json"):
            return None, dumps({"schema_version": 1, "packages": [first, later]}).encode()
        assert target == "/catalog/" + first["package_url"]
        return None, body

    monkeypatch.setattr(network, "_send", send)
    source = add(http, url)
    change = ok(preview(http, source["id"], first["id"]))
    key = ok(submit(http, change["preview_id"], "install"))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    binding = ok(http.get(ALICE + "/installations"))["installations"][0]
    requests.clear()
    for reply in (preview(http, source["id"], first["id"], "1.1.0"),
                  http.post(f"{ALICE}/installations/{binding['id']}/preview-update")):
        assert reply.status_code == 502
        assert reply.json()["error"]["code"] == "source_unavailable"
    assert requests == []


def test_private_http_index_and_packages_use_same_configured_port(market_app):
    ip = os.environ.get("KEMO_STORE_TEST_BIND")
    if not ip:
        pytest.skip("Set KEMO_STORE_TEST_BIND to an isolated local RFC 1918 IPv4 address")

    http, market, _ = market_app
    first, body = skill("lan-notes")
    later, body2 = skill("lan-notes", "1.1.0")
    documents = {
        "/catalog/" + first["package_url"]: body,
        "/catalog/" + later["package_url"]: body2,
        "/catalog/kemo-index.json": dumps({"schema_version": 1, "packages": [first]}).encode(),
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers["Host"]))
            if self.path == "/kemo-index.json":
                self.send_response(302)
                self.send_header("Location", "/catalog/kemo-index.json")
                self.end_headers()
            elif self.path in documents:
                data = documents[self.path]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer((ip, 0), Handler) as server:
        address = f"{ip}:{server.server_port}"
        url = f"http://{address}/kemo-index.json"
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            source = add(http, url)
            assert source["status"] == "ready", source
            entry = ok(http.get(ALICE + "/catalog"))["packages"][0]
            assert entry["id"] == first["id"] and entry["source_trust"] == "third_party"
            change = ok(preview(http, source["id"], first["id"]))
            key = ok(submit(http, change["preview_id"], "install"))["store_task_id"]
            assert wait_task(http, key)["status"] == "succeeded"

            documents["/catalog/kemo-index.json"] = dumps({"schema_version": 1, "packages": [first, later]}).encode()
            ok(http.post(f"{ALICE}/sources/{source['id']}/refresh"))
            binding = ok(http.get(ALICE + "/installations"))["installations"][0]
            change = ok(http.post(f"{ALICE}/installations/{binding['id']}/preview-update"))
            key = ok(submit(http, change["preview_id"], "update"))["store_task_id"]
            assert wait_task(http, key)["status"] == "succeeded"
            assert "Version 1.1.0" in (market.state.root / change["targets"][0] / "SKILL.md").read_text()

            ok(http.delete(f"{ALICE}/sources/{source['id']}"))
            assert ok(http.get(ALICE + "/installations"))["installations"][0]["version"] == "1.1.0"
            assert add(http, url)["id"] == source["id"]
        finally:
            server.shutdown()
            worker.join(timeout=5)

    assert all(host == address for _, host in requests)
    assert {path for path, _ in requests} == {
        "/kemo-index.json", "/catalog/kemo-index.json",
        "/catalog/" + first["package_url"], "/catalog/" + later["package_url"],
    }
    reply = http.post(f"{ALICE}/sources/{source['id']}/refresh")
    assert reply.json()["error"]["code"] == "source_unavailable"
    assert ok(http.get(ALICE + "/sources"))["sources"][0]["status"] == "error"
    assert preview(http, source["id"], later["id"], "1.1.0").status_code == 409


def test_unbound_standalone_ledger_record_is_not_a_market_task(host):
    http, market, _, _ = host
    ledger = TaskLedger(market.state.root, "alice")
    task = AgentTask("agent-task-" + "a" * 32, "capability_installer", {}, source="store", session_id="store-alice")
    ledger.register(task, None, standalone=True)
    assert http.get(f"/api/users/alice/workspace/agents/{task.id}?source=store&session_id=store-alice").status_code == 404


def test_local_upload_module_permission_data_retention_and_repair(host):
    http, market, _, _ = host
    info = {"schema_version": 1, "id": "garden-monitor", "name": "Garden Monitor", "version": "1.0.0",
            "primary_kind": "sense", "supported_scopes": ["global"], "compatibility": ">=2.1,<3",
            "components": [{"kind": "sense", "name": "garden_monitor", "scope": "global",
                            "source": "components/sense.zip", "target": "sense/garden_monitor"}]}
    definition = {"kind": "sense", "name": "Garden Monitor", "explain": "Fixture only", "health": "异常",
                  "input_open": True, "input_file": "input.md", "control_open": False, "update_script": "update.py"}
    raw = archive({"kemo-package.json": dumps(info), "components/sense.zip": archive({
        "module.yaml": yaml.safe_dump(definition), "input.md": "初始内容",
        "update.py": "raise RuntimeError('statical install must not run module code')",
    })})
    prepared = ok(http.post(ALICE + "/packages/local/preview", files={"file": ("garden.zip", raw)}))
    assert prepared["install_scope"] == "global"
    assert prepared["package_sha256"] == digest(raw)
    key = ok(submit(http, prepared["preview_id"], "local-sense"))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    root = market.state.root / "sense/garden_monitor"
    (root / "input.md").write_text("用户运行数据", "utf-8")
    new_definition = yaml.safe_dump({**definition, "health": "正常"})
    (root / "module.yaml").write_text(new_definition, "utf-8")
    rows = ok(http.get(ALICE + "/installations"))["installations"]
    assert len(rows) == 1 and rows[0]["status"] == "installed" and "enabled" not in rows[0]
    (root / "update.py").unlink()
    assert ok(http.get(ALICE + "/installations"))["installations"][0]["status"] == "broken"
    path = f"{ALICE}/installations/{rows[0]['id']}"
    repair = ok(http.post(path + "/preview-repair"))
    key = ok(submit(http, repair["preview_id"], "repair-sense"))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    assert (root / "update.py").is_file()
    remove = ok(http.post(path + "/preview-uninstall"))
    key = ok(submit(http, remove["preview_id"], "uninstall-sense"))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    assert (root / "input.md").read_text("utf-8") == "用户运行数据"
    assert not (root / "module.yaml").exists()
    assert ok(http.get(ALICE + "/installations"))["installations"] == []


def test_queued_definition_change_blocks_and_interrupted_writes_are_not_replayed(host):
    http, market, provider, peers = host
    peers.publish(SHOP, skill("first"), skill("second"), skill("pending"))
    source = add(http)["id"]
    provider.gate.clear()
    try:
        p = ok(preview(http, source, "first"))
        first = ok(submit(http, p["preview_id"], "first"))["store_task_id"]
        assert provider.entered.wait(8)
        p = ok(preview(http, source, "second"))
        second = ok(submit(http, p["preview_id"], "second"))["store_task_id"]
        p = ok(preview(http, source, "pending"))
        pending = ok(submit(http, p["preview_id"], "pending"))["store_task_id"]
        # Seed only the durable business state a process would have left.
        with market.state.db(write=True) as db:
            db.execute("UPDATE tasks SET status='installing' WHERE id=?", (pending,))
        agent = market.state.root / "agents/capability_installer/AGENT.md"
        agent.write_text(agent.read_text("utf-8") + "\nChanged definition.", "utf-8")
    finally:
        provider.gate.set()
    assert wait_task(http, first)["status"] == "succeeded"
    assert wait_task(http, second)["status"] == "blocked"
    market.queue.close()
    reopened = create_app(root=market.state.root)
    with TestClient(reopened, client=("127.0.0.1", 51111)) as resumed:
        result = wait_task(resumed, pending)
        assert result["status"] == "interrupted_unknown"
        assert not result["can_retry"]
        assert resumed.post(f"{ALICE}/tasks/{pending}/retry").status_code == 409
    assert not (market.state.root / "users/alice/user_skills/user_create/pending").exists()


def test_backup_authentication_and_web_body_bounds(host):
    http, market, _, _ = host
    protected = create_app(root=market.state.root, auth_config=WebAuthConfig(access_token="market-test-token"))
    with TestClient(protected, client=("127.0.0.1", 51111)) as private:
        assert private.get(ALICE + "/sources").status_code == 401
        ok(private.post("/api/auth/token", json={"token": "market-test-token"}))
        assert private.get(ALICE + "/sources").headers["cache-control"] == "private, no-store"
        assert private.get("/api/users/not-a-user/store/sources").status_code == 404
        assert private.get("/api/users/alice/store/data").status_code == 404
    oversize = http.post(ALICE + "/backup/preview", content=b"",
                         headers={"Content-Length": str(17 * 1024 ** 2)})
    assert oversize.status_code == 413
    oversize = http.post(ALICE + "/tasks", content=iter([b" ", b" " * (2 * 1024 ** 2)]),
                         headers={"Content-Type": "application/json"})
    assert oversize.status_code == 413


def test_new_manual_file_during_install_is_not_overwritten(host, monkeypatch):
    http, market, _, _ = host
    peers = skill("race-fixture")
    p = ok(http.post(ALICE + "/packages/local/preview", files={"file": ("race.zip", peers[1])}))
    target = market.state.root / p["targets"][0] / "SKILL.md"
    prepare = installer.Change.prepare

    def concurrent_file(change):
        target.parent.mkdir(parents=True)
        target.write_text("# 独立加入的技能", "utf-8")
        prepare(change)

    monkeypatch.setattr(installer.Change, "prepare", concurrent_file)
    key = ok(submit(http, p["preview_id"], "racing"))["store_task_id"]
    row = wait_task(http, key)
    assert row["status"] == "rolled_back" and row["error_code"] == "target_conflict"
    assert target.read_text("utf-8") == "# 独立加入的技能"
    assert ok(http.get(ALICE + "/installations"))["installations"][0]["ownership"] == "external"


def test_downloaded_template_contains_a_matching_installable_sample(host):
    _, market, _, _ = host
    with zipfile.ZipFile(ROOT / "web/frontend/public/market/kemo-market-template.zip") as z:
        from store.runtime.catalog import read_index
        rows = read_index(z.read("kemo-index.json"), "https://example.test/kemo-index.json")
        payload, scope = read_payload(market.state, z.read("field-notes-1.0.0.zip"), user="alice",
                                      version=market.catalog.version, entry=rows[0], scope="user")
    assert payload.manifest.id == "field-notes" and scope == "user"
