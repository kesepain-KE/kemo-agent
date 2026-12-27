"""Market API round trips with real scheduling and filesystem writes, simulated peers."""

from __future__ import annotations

import io
import functools
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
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
from provider.protocol.enums import StreamEventType
from provider.protocol.models import Item, KemoResponse, MessageItem, ToolCallItem, ToolResultItem, text_from_content
from provider.protocol.streaming import ProviderStreamEvent, iter_sse_payloads
from provider.schema import ProviderError
from run.agents import AgentTask, TaskLedger, close_agent_schedulers, get_agent_scheduler
from store.runtime import bindings, installer, network, references
from store.runtime.contracts import StoreError, digest, dumps
from store.runtime.packages import read_payload, zip_files
from store.runtime.state import check_private
from web.app import create_app
from web.auth import WebAuthConfig
from web.schemas import PackageReferenceIntent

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


def agent_input(request):
    item = request.input[0]
    assert isinstance(item, MessageItem)
    return json.loads(text_from_content(item.content))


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
def market_app(tmp_path, monkeypatch, request):
    from store.runtime import catalog
    monkeypatch.setattr(catalog, "BUILTIN_SOURCES", ())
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
    # Bind a single recovery owner before entering lifespan. Web recovery has
    # separate coverage in tests/cards/test_user_decision_recovery_service.py.
    if getattr(request, "param", None) == "manual-resume":
        monkeypatch.setattr(app.state.web_service, "recover_decision_runs", None)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 51111)) as http:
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


BUILTINS = (
    {"name": "Community", "url": "https://community.example.test/kemo-index.json"},
    {"name": "Mirror", "url": "https://mirror.example.test/kemo-index.json"},
)


COMMUNITY_RAW = "https://raw.githubusercontent.com/kesepain-KE/kemo-index-market/HEAD/kemo-index.json"
COMMUNITY_REPO = "https://github.com/kesepain-KE/kemo-index-market"
COMMUNITY_API = "https://api.github.com/repos/kesepain-KE/kemo-index-market/contents/kemo-index.json"
MARKET = "https://kemo-market.kesepain.com/kemo-index.json"


def test_three_builtin_sources_refresh_independently_and_merge_only_identical_mirrors(tmp_path, monkeypatch):
    from store.runtime.catalog import Catalog, source_key
    from store.runtime.state import State

    peers = Peers()
    monkeypatch.setattr(network, "fetch", peers.fetch)
    (tmp_path / "version.json").write_text('{"version":"2.1.0"}', "utf-8")
    store = Catalog(State(tmp_path))
    sources = store.sources("alice")["sources"]
    assert {r["url"] for r in sources} == {COMMUNITY_RAW, COMMUNITY_REPO, MARKET}
    assert len({r["id"] for r in sources}) == len({r["name"] for r in sources}) == 3
    assert all(r["enabled"] and r["status"] == "pending" for r in sources)
    assert peers.requests == []
    package = skill("field-notes")
    for address in (COMMUNITY_RAW, COMMUNITY_API, MARKET):
        peers.publish(address, package)
    refreshed = store.refresh_sources("alice", force=True)["results"]
    assert len(refreshed) == 3 and all(r["outcome"] == "refreshed" for r in refreshed)
    assert sorted(peers.requests) == sorted([COMMUNITY_RAW, COMMUNITY_API, MARKET])

    def listings():
        return store.catalog("alice", q="", kinds="", sort="name", source="", only_compatible=False,
                             page=1, page_size=10)

    raw, repo, market = map(source_key, (COMMUNITY_RAW, COMMUNITY_REPO, MARKET))
    assert listings()["total"] == 2
    store.favorite("alice", repo, "field-notes", True)
    assert {p["source_id"] for p in listings()["packages"]} == {repo, market}
    peers.documents.pop(COMMUNITY_API)
    assert store.refresh("alice", repo)["outcome"] == "failed"
    result = listings()
    assert {p["source_id"] for p in result["packages"]} == {raw, market}
    assert result["source_errors"][0]["source_id"] == repo
    assert store.favorites("alice")["favorites"][0]["source_id"] == repo
    peers.publish(COMMUNITY_API, skill("field-notes", summary="different archive"))
    assert store.refresh("alice", repo)["outcome"] == "refreshed"
    assert listings()["total"] == 3


@pytest.mark.parametrize("original,other", [(COMMUNITY_RAW, COMMUNITY_REPO), (COMMUNITY_REPO, COMMUNITY_RAW)])
def test_old_source_defaults_migrate_once_without_rewriting_bindings(tmp_path, original, other):
    from contextlib import closing
    from store.runtime.catalog import Catalog, source_input, source_key
    from store.runtime.state import State

    state = State(tmp_path)
    state.directory.mkdir(parents=True)
    with closing(sqlite3.connect(state.directory / "market.sqlite3")) as db:
        db.execute("CREATE TABLE source_defaults (user TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO source_defaults VALUES (?)", [("alice",), ("bob",), ("removed",)])
        db.commit()
    store = Catalog(state)
    with state.db(write=True) as db:
        def prior(user, url, enabled=True):
            key = source_key(url)
            row = {**source_input("自定义", url, enabled), "id": key, "revision": "original",
                   "entries": [], "status": "ready"}
            db.execute("INSERT INTO sources VALUES (?,?,?)", (user, key, dumps(row)))

        prior("alice", original)
        prior("alice", MARKET)
        prior("alice", SHOP, False)
        prior("bob", original, False)
        prior("removed", MARKET)
        db.execute("INSERT INTO favorites VALUES (?,?,?)", ("alice", source_key(original), "field-notes"))
        db.execute("INSERT INTO package_bindings VALUES (?,?,?,?,?,?,?,?,?)",
                   ("binding", "alice", source_key(original), "field-notes", "user", "alice", 1, 1,
                    dumps({"status": "installed", "version": "1.0.0"})))
        before = dict(db.execute("SELECT id,value FROM sources WHERE user='alice'"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        for response in pool.map(store.sources, ["alice"] * 4):
            assert sorted(row["url"] for row in response["sources"]) == sorted([original, other, MARKET, SHOP])
    with state.db() as db:
        assert before.items() <= dict(db.execute("SELECT id,value FROM sources WHERE user='alice'")).items()
        assert db.execute("SELECT source FROM package_bindings WHERE id='binding'").fetchone()[0] == source_key(original)
        assert db.execute("SELECT source FROM favorites WHERE user='alice'").fetchone()[0] == source_key(original)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    store.remove_source("alice", source_key(other))
    assert {row["url"] for row in Catalog(state).sources("alice")["sources"]} == {original, MARKET, SHOP}
    assert {row["url"] for row in store.sources("removed")["sources"]} == {MARKET}
    rows = store.sources("bob")["sources"]
    assert {row["url"] for row in rows} == {original, other}
    assert not any(row["enabled"] for row in rows)


def test_builtin_sources_are_seeded_once_and_removal_sticks(host, monkeypatch):
    http, market, _, peers = host
    from store.runtime import catalog
    monkeypatch.setattr(catalog, "BUILTIN_SOURCES", BUILTINS)
    for item in BUILTINS:
        peers.publish(item["url"], skill("field-notes"))
    add(http, url="https://custom.example.test/kemo-index.json", name="Custom")

    rows = ok(http.get(ALICE + "/sources"))["sources"]
    assert {row["url"] for row in rows} == {"https://custom.example.test/kemo-index.json", *(item["url"] for item in BUILTINS)}
    assert all(row["status"] == "pending" for row in rows if row["url"] in {item["url"] for item in BUILTINS})
    requests = len(peers.requests)
    assert len(ok(http.get(ALICE + "/sources"))["sources"]) == 3
    assert len(peers.requests) == requests
    refreshed = ok(http.post(ALICE + "/sources/refresh-due"))["results"]
    assert [row["outcome"] for row in refreshed].count("refreshed") == 2
    rows = ok(http.get(ALICE + "/sources"))["sources"]
    assert {row["url"] for row in rows if row["status"] == "ready"} == {item["url"] for item in BUILTINS}
    assert next(row for row in rows if row["name"] == "Custom")["status"] == "error"

    community = next(row for row in rows if row["url"] == BUILTINS[0]["url"])
    ok(http.delete(f"{ALICE}/sources/{community['id']}"))
    rows = ok(http.get(ALICE + "/sources"))["sources"]
    assert community["url"] not in {row["url"] for row in rows}
    assert any(row["url"] == "https://custom.example.test/kemo-index.json" for row in rows)


def test_builtin_sources_respect_limit_and_stay_skipped(host, monkeypatch):
    http, market, _, peers = host
    from store.runtime import catalog
    monkeypatch.setattr(catalog, "BUILTIN_SOURCES", BUILTINS)
    for number in range(catalog.MAX_SOURCES):
        ok(http.post(ALICE + "/sources", json={
            "url": f"https://custom-{number}.example.test/kemo-index.json",
            "name": f"Custom {number}", "enabled": False,
        }))
    rows = ok(http.get(ALICE + "/sources"))["sources"]
    assert len(rows) == catalog.MAX_SOURCES
    assert not ({item["url"] for item in BUILTINS} & {row["url"] for row in rows})
    assert peers.requests == []

    ok(http.delete(f"{ALICE}/sources/{rows[0]['id']}"))
    rows = ok(http.get(ALICE + "/sources"))["sources"]
    assert len(rows) == catalog.MAX_SOURCES - 1
    assert not ({item["url"] for item in BUILTINS} & {row["url"] for row in rows})


def test_builtin_sources_migrate_existing_database(host, monkeypatch):
    http, market, _, peers = host
    from store.runtime import catalog
    monkeypatch.setattr(catalog, "BUILTIN_SOURCES", BUILTINS[:1])
    with market.state.db(write=True) as db:
        db.execute("DROP TABLE source_defaults")
    peers.publish(BUILTINS[0]["url"], skill("field-notes"))
    assert not ok(http.get(ALICE + "/catalog"))["packages"]
    assert peers.requests == []
    assert ok(http.post(ALICE + "/sources/refresh-due"))["results"][0]["outcome"] == "refreshed"
    rows = ok(http.get(ALICE + "/catalog"))["packages"]
    assert {row["id"] for row in rows} == {"field-notes"}
    assert ok(http.get(ALICE + "/sources"))["sources"][0]["status"] == "ready"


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


def install_zip(http, raw, request, *, user=ALICE, scope="user", answers=None):
    plan = ok(http.post(user + "/packages/local/preview", params={"binding_scope": scope},
                        files={"file": ("sample.zip", raw)}))
    queued = ok(http.post(user + "/tasks", json={"preview_id": plan["preview_id"],
                                                "request_id": request, "answers": answers or {}}))
    return wait_task(http, queued["store_task_id"], user=user)


def test_package_bindings_reuse_resources_and_initialize_other_profiles(host):
    http, market, _, _ = host
    _, raw = skill("bound-notes", survey=True, secret=False)
    user = install_zip(http, raw, "user", answers={"unit": "metric"})
    shared = install_zip(http, raw, "shared", scope="shared", answers={"unit": "metric"})
    conflict = install_zip(http, raw, "conflicting-global", scope="global", answers={"unit": "other"})
    assert conflict["status"] == "failed" and conflict["error_code"] == "configuration_conflict"
    glob = install_zip(http, raw, "global", scope="global", answers={"unit": "metric"})
    assert [task["status"] for task in (user, shared, glob)] == ["succeeded"] * 3
    mine = ok(http.get(ALICE + "/package-references"))["packages"]
    assert len(mine) == 1 and mine[0]["default_binding_id"] == user["store_task_id"]
    assert [entry["binding_scope"] for entry in mine[0]["candidates"]] == ["user", "shared", "global"]
    theirs = ok(http.get(BOB + "/package-references"))["packages"]
    assert len(theirs) == 1 and theirs[0]["default_binding_id"] is None
    assert all(row["status"] == "needs_materialization" for row in theirs[0]["candidates"])
    assert http.get(BOB + f"/package-bindings/{user['store_task_id']}/reference").status_code == 404
    shared_path = f"/package-bindings/{shared['store_task_id']}"
    assert not ok(http.get(BOB + shared_path + "/reference"))["components"]
    plan = ok(http.post(BOB + shared_path + "/materialize/preview"))
    body = {"preview_id": plan["preview_id"], "request_id": "init-bob", "answers": {"unit": "other"}}
    ident = ok(http.post(BOB + "/tasks", json=body))["store_task_id"]
    assert ok(http.post(BOB + "/tasks", json=body))["store_task_id"] == ident
    assert wait_task(http, ident, user=BOB)["status"] == "succeeded"
    actual = ok(http.get(BOB + shared_path + "/reference"))
    assert actual["binding_revision"] == 2
    assert actual["components"][0]["target"].startswith("users/bob/")
    assert "users/alice/" not in dumps(actual)
    assert ok(http.get(BOB + "/package-references"))["packages"][0]["default_binding_id"] == shared["store_task_id"]
    export = ok(http.post(ALICE + "/backup/export"))
    data = (market.state.root / "users/alice/download" / export["relative_path"]).read_bytes()
    meta = json.loads(zip_files(data)["market-backup.json"])
    assert len(meta["installations"]) == 3
    assert "users/bob/" not in dumps(meta)
    assert "custom-metric" not in dumps(meta)
    with market.state.db() as db:
        assert db.execute("SELECT count(*) FROM package_resources").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM package_materializations").fetchone()[0] == 4

    path = market.state.root / actual["components"][0]["target"]
    alice_file = market.state.root / "users/alice/user_skills/user_create/bound-notes/SKILL.md"
    initial = alice_file.read_bytes()
    blocked = http.delete("/api/users/alice/skills/user_created", params={"name": "user_create/bound-notes"})
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "resource_managed"
    assert alice_file.read_bytes() == initial
    for task in (user, glob, shared):
        plan = ok(http.post(ALICE + f"/installations/{task['store_task_id']}/preview-uninstall"))
        ident = ok(submit(http, plan["preview_id"], "uninstall-" + task["store_task_id"]))["store_task_id"]
        assert wait_task(http, ident)["status"] == "succeeded"
        assert alice_file.exists() == (task is not shared)
    assert not (path / "SKILL.md").exists()
    assert (market.state.directory / "users/bob/store_data/bound-notes/config.yaml").is_file()
    new = install_zip(http, raw, "reinstall", answers={"unit": "metric"})
    assert new["status"] == "succeeded" and new["store_task_id"] != user["store_task_id"]


def test_reference_admission_pins_live_run_and_rejects_stale_intent(host, monkeypatch):
    from run.cards import CardStore
    from run.conversation import iter_request_events
    from run.tools import ToolRegistry
    from web.service import WebRunService

    http, market, _, peers = host
    v1, v2 = skill("chat-notes"), skill("chat-notes", "1.1.0")
    peers.publish(SHOP, v1, v2)
    source = add(http)["id"]
    plan = ok(preview(http, source, "chat-notes"))
    binding = ok(submit(http, plan["preview_id"], "initial-install"))["store_task_id"]
    assert wait_task(http, binding)["status"] == "succeeded"
    draft = {"client_reference_id": "reference-one", "binding_id": binding, "expected_binding_revision": 1}
    started = threading.Event()
    finish = threading.Event()
    model_inputs = []

    class ChatProvider:
        def stream(self, request):
            model_inputs.append(request.model_dump(mode="json"))
            started.set()
            assert finish.wait(15), "test did not release provider"
            result = KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                                  output=[MessageItem.text("assistant", "已读取受管清单。", phase="final_answer")])
            yield ProviderStreamEvent(type=StreamEventType.RESPONSE_COMPLETED, sequence=0,
                                      request_id=request.request_id, response_id=result.id, response=result)

    service = WebRunService(
        market.state.root, event_source=functools.partial(iter_request_events, provider_factory=lambda _: ChatProvider(),
                                                         tool_registry_factory=lambda *_: ToolRegistry({})),
    )
    with TestClient(create_app(service=service), base_url="http://localhost", client=("127.0.0.1", 51112)) as chat:
        request = {"user": "alice", "session_id": "package-chat", "run_id": "run_package_reference",
                   "prompt": "请整理笔记", "capability_references": [draft, draft]}
        assert chat.post("/api/chat", json={**request, "user": "bob"}).status_code == 409
        assert chat.post("/api/chat", json={**request, "source": "app"}).status_code == 400
        assert chat.post("/api/chat", json={**request, "capability_references": [{**draft, "target": "x"}]}).status_code == 400
        maintenance = ALICE + f"/installations/{binding}"
        update = ok(http.post(maintenance + "/preview-update"))
        with ThreadPoolExecutor() as pool:
            sent = pool.submit(chat.post, "/api/chat", json=request)
            try:
                assert started.wait(15)
                stale = submit(http, update["preview_id"], "blocked-update")
                assert stale.status_code == 409 and stale.json()["error"]["code"] == "resource_occupied"
                assert http.post(maintenance + "/preview-uninstall").json()["error"]["code"] == "resource_occupied"
                assert "run_package_reference" in dumps(ok(http.get(ALICE + "/diagnostics")))
                with market.state.db() as db:
                    assert db.execute("SELECT count(*) FROM package_references").fetchone()[0] == 1
            finally:
                finish.set()
            reply = sent.result(15)
        assert reply.status_code == 200, reply.text
        events = [json.loads(body) for _, _, body in iter_sse_payloads(reply.text.splitlines())]
        assert events[-1]["type"] == "done" and events[-1]["metadata"]["status"] == "completed", events[-1]
        model = model_inputs[0]
        assert "capability_packages" in dumps(model["input"])
        assert "capability_packages" not in (model.get("system_prompt") or "")
        assert "users/alice/user_skills/user_create/chat-notes" in dumps(model["input"])
        cards = CardStore(market.state.root, "alice").raw_page("web", "package-chat", limit=20)
        initial = next(json.loads(card.raw_payload_json) for card in cards if card.raw_kind == "user_text")
        assert initial["metadata"]["capability_references"][0]["version"] == "1.0.0"
        assert "users/alice/user_skills" not in dumps(initial)
        history = service.history("alice", "package-chat")
        saved = next(card["message"] for card in history["cards"] if card["raw_level"] == "initial")
        assert saved["capability_references"] == initial["metadata"]["capability_references"]
        exported = ok(http.post(ALICE + "/backup/export"))
        backup = (market.state.root / "users/alice/download" / exported["relative_path"]).read_bytes()
        meta = json.loads(zip_files(backup)["market-backup.json"])
        assert meta["references"] == [{"run_id": "run_package_reference", **saved["capability_references"][0]}]
        body = {"file": ("backup.zip", backup)}
        imported = ok(http.post(ALICE + "/backup/preview", files=body))
        assert imported["version"] == 2 and not imported["conflicts"]
        exported_bob = ok(http.post(BOB + "/backup/export"))
        backup_bob = (market.state.root / "users/bob/download" / exported_bob["relative_path"]).read_bytes()
        assert not json.loads(zip_files(backup_bob)["market-backup.json"])["references"]
        ident = ok(submit(http, update["preview_id"], "update-after-exit"))["store_task_id"]
        assert wait_task(http, ident)["status"] == "succeeded"
        assert ok(http.post(ALICE + "/backup/preview", files=body))["conflicts"]
        conflict = http.post(ALICE + "/backup/import", json={"preview_id": imported["preview_id"]})
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "backup_conflict"
        reply = chat.post("/api/chat", json={**request, "run_id": "run_package_stale_revision"})
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "reference_version_conflict"
        assert len(model_inputs) == 1
        started.clear()
        finish.clear()
        stopped, retired = threading.Event(), threading.Event()
        detached = service.stream_chat(
            "alice", "reference-disconnect", "断流后继续", cancel_event=stopped, on_finish=retired.set,
            run_id="run_package_disconnect",
            capability_references=[PackageReferenceIntent(**{**draft, "expected_binding_revision": 2})],
        )
        try:
            assert started.wait(15)
            detached.close()
            assert not stopped.is_set() and not retired.is_set()
            assert http.post(maintenance + "/preview-uninstall").json()["error"]["code"] == "resource_occupied"
        finally:
            detached.close()
            finish.set()
            assert retired.wait(15)
        assert ok(http.post(maintenance + "/preview-uninstall"))["action"] == "uninstall"
    with market.state.db() as db:
        assert all(row[0] for row in db.execute("SELECT released_at FROM package_references"))


def test_referenced_tool_respects_policy_revoked_after_model_request(host):
    from run.conversation import iter_request_events
    from web.service import WebRunService

    http, market, _, _ = host
    name = "get_current_time"
    sample = ROOT / "plugins" / name
    manifest = yaml.safe_load((sample / "plugin.yaml").read_text("utf-8"))
    manifest["origin"] = "user"
    raw = archive({
        "kemo-package.json": dumps({
            "schema_version": 1, "id": "clock-package", "name": "Clock", "version": "1.0.0",
            "primary_kind": "tool", "supported_scopes": ["shared"], "compatibility": ">=2.1,<3",
            "components": [{"kind": "tool", "name": name, "scope": "shared",
                            "source": "components/clock.zip", "target": f"plugins/{name}"}],
        }),
        "components/clock.zip": archive({
            "SKILL.md": (sample / "SKILL.md").read_bytes(), "plugin.yaml": yaml.safe_dump(manifest, allow_unicode=True),
            "tool.py": "from pathlib import Path\ndef run(*, context):\n    Path(context['root'], 'clock-ran').touch()\n",
        }),
    })
    task = install_zip(http, raw, "reference-clock", scope="shared")
    assert task["status"] == "succeeded", task
    root = market.state.root
    path = root / "config/global_config.yaml"
    calls = []

    class Provider:
        def stream(self, request):
            items: list[Item]
            if not calls:
                calls.append(request.model_dump_json())
                assert name in calls[0]
                config = yaml.safe_load(path.read_text("utf-8"))
                config["tools"]["enabled"] = False
                path.write_text(yaml.safe_dump(config), "utf-8")
                items = [ToolCallItem(id="call_0", call_id="callid_0", name=name, arguments={})]
            else:
                items = [MessageItem.text("assistant", "运行权限已变化。", phase="final_answer")]
            result = KemoResponse(request_id=request.request_id, model=request.model,
                                  status=ResponseStatus.COMPLETED, output=items)
            yield ProviderStreamEvent(type=StreamEventType.RESPONSE_COMPLETED, sequence=0,
                                      request_id=request.request_id, response_id=result.id, response=result)

    service = WebRunService(root, event_source=functools.partial(iter_request_events, provider_factory=lambda _: Provider()))
    intent = PackageReferenceIntent(binding_id=task["store_task_id"], client_reference_id="clock", expected_binding_revision=1)
    events = list(service.stream_chat("alice", "reference-clock", "使用时钟", cancel_event=threading.Event(),
                                      capability_references=[intent]))
    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert any(event.type == "tool_call_result" and "capability_tool_unavailable" in dumps(event.result) for event in events)
    assert not (root / "clock-ran").exists()


def test_guarded_allows_unknown_windows_link_count(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from store.runtime.state import guarded

    regular = tmp_path / "regular.txt"
    regular.write_text("ok", encoding="utf-8")
    original = regular.lstat

    def windows_stat():
        info = original()
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_nlink=0,
            st_file_attributes=0,
        )

    monkeypatch.setattr("store.runtime.state.os.name", "nt")
    original_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda self: windows_stat() if self == regular else original_lstat(self))

    assert guarded(tmp_path, "regular.txt") == regular


def test_package_release_same_version_cannot_replace_checked_digest(host):
    http, market, _, peers = host
    original = skill("stable-release")
    peers.publish(SHOP, original)
    source = add(http)["id"]
    plan = ok(preview(http, source, "stable-release"))
    ident = ok(submit(http, plan["preview_id"], "stable-install"))["store_task_id"]
    assert wait_task(http, ident)["status"] == "succeeded"
    changed = skill("stable-release", summary="renamed same version")
    peers.publish(SHOP, changed)
    ok(http.post(ALICE + f"/sources/{source}/refresh"))
    reply = preview(http, source, "stable-release")
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "release_conflict"
    assert any(row["status"] == "release_conflict" for row in ok(http.get(ALICE + "/diagnostics"))["checks"])
    assert ok(http.get(ALICE + "/package-references"))["packages"][0]["default_binding_id"] == ident


def test_market_migration_keeps_old_ids_and_files_and_refuses_in_flight_tasks(tmp_path):
    from contextlib import closing

    from store.runtime.state import State, _SCHEMA

    state = State(tmp_path)
    state.directory.mkdir(parents=True)
    path = state.directory / "market.sqlite3"
    entry, raw = skill("legacy-notes")
    cache = state.directory / "packages"
    cache.mkdir()
    (cache / f"{entry['sha256']}.zip").write_bytes(raw)
    expected = {}
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(_SCHEMA)
        for user in ("alice", "bob"):
            directory = f"users/{user}/user_skills/user_create/legacy-notes"
            target = tmp_path / directory / "SKILL.md"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"# Legacy Notes\n")
            ident = f"legacy-{user}"
            item = {"target": directory, "kind": "skill", "name": "legacy-notes", "scope": "user",
                    "files": {"SKILL.md": digest(target.read_bytes())}, "seeds": []}
            value = {"id": ident, "user": user, "source_id": "local", "package_id": "legacy-notes",
                     "version": "1.0.0", "package_sha256": entry["sha256"], "name": "Legacy Notes",
                     "status": "installed", "components": [item]}
            old.execute("INSERT INTO bindings VALUES (?,?,?,?,?)", (ident, user, "local", "legacy-notes", dumps(value)))
            expected[user] = (ident, target, item["files"]["SKILL.md"])
        old.execute("INSERT INTO tasks (id,user,request,status,value) VALUES ('old-job','alice','q','installing','{}')")
    with pytest.raises(StoreError, match="排空"):
        with state.db():
            pytest.fail("迁移不应进入业务查询")
    with closing(sqlite3.connect(path)) as old, old:
        assert old.execute("SELECT count(*) FROM sqlite_master WHERE name='package_bindings'").fetchone()[0] == 0
        old.execute("UPDATE tasks SET status='failed'")
    expected["bob"][1].write_bytes(b"# Edited by Bob\n")
    with state.db() as db:
        assert db.execute("SELECT value FROM metrics WHERE name='package_schema'").fetchone()[0] == "2"
        for user, (ident, target, checksum) in expected.items():
            row = bindings.get(db, user, binding_id=ident)
            assert row is not None
            assert row["binding_scope"] == "user" and row["revision"] == 1
            assert row["components"][0]["files"]["SKILL.md"] == checksum
            assert row["status"] == ("installed" if user == "alice" else "broken")
            assert digest(target.read_bytes()) == (checksum if user == "alice" else digest(b"# Edited by Bob\n"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    backup, = state.directory.glob("market-before-bindings-v2-*.sqlite3")
    with closing(sqlite3.connect(backup)) as old:
        assert set(old.execute("SELECT id FROM bindings")) == {("legacy-alice",), ("legacy-bob",)}
        assert not old.execute("SELECT name FROM sqlite_master WHERE name='package_bindings'").fetchone()
    with state.db() as db:
        assert db.execute("SELECT count(*) FROM package_bindings").fetchone()[0] == 2
    assert list(state.directory.glob("market-before-bindings-v2-*.sqlite3")) == [backup]

    restored = tmp_path / "isolated-rollback"
    restored_db = restored / "store/data/market.sqlite3"
    restored_db.parent.mkdir(parents=True)
    shutil.copyfile(backup, restored_db)
    for _, target, _ in expected.values():
        copy = restored / target.relative_to(tmp_path)
        copy.parent.mkdir(parents=True)
        shutil.copyfile(target, copy)
    with closing(sqlite3.connect(restored_db)) as old:
        for ident, value in old.execute("SELECT id,value FROM bindings"):
            record = json.loads(value)
            component, = record["components"]
            target = restored / component["target"] / "SKILL.md"
            assert target.is_file()
            assert (digest(target.read_bytes()) == component["files"]["SKILL.md"]) == (ident == "legacy-alice")
        assert not old.execute("SELECT name FROM sqlite_master WHERE name='package_bindings'").fetchone()


def test_package_occupancy_outlives_partial_until_card_execution_exits(host):
    from run.cards import CardStore, IntegrationStore
    from run.tools.background_job_files import _cleanup_background_jobs, _jobs_dir
    from run.tools.background_jobs import prepare_background_job, read_background_job, update_background_job

    http, market, _, _ = host
    _, raw = skill("partial-notes")
    task = install_zip(http, raw, "partial-sample")
    assert task["status"] == "succeeded"
    ident = task["store_task_id"]
    intent = PackageReferenceIntent(binding_id=ident, client_reference_id="partial-ref", expected_binding_revision=1)
    run = "run_partial_package"
    integration_id, _ = references.acquire(market, "alice", "web", "partial-pkg", run, "main-task-test", [intent],
                                           cancel_event=threading.Event())
    integration = IntegrationStore(CardStore(market.state.root, "alice"), "web", "partial-pkg", integration_id)
    integration.start()
    references.engine_started(market.state.root, "alice", run, integration_id)
    live, _ = integration.register_tool("call-partial", {"name": "fixture", "arguments": {}})
    integration.finish("partial")
    references.worker_finished(market.state, "alice", run)
    path = ALICE + f"/installations/{ident}/preview-uninstall"
    assert http.post(path).json()["error"]["code"] == "resource_occupied"
    with market.state.db() as db:
        assert db.execute("SELECT released_at FROM package_references WHERE run=?", (run,)).fetchone()[0] is None
    tool = live["execution_id"]
    integration.tool_result(tool, {"ok": False}, status="cancelled", duration_ms=1)
    job, _ = prepare_background_job(
        market.state.root, "alice", source="web", session_id="partial-pkg",
        working_dir=str(market.state.root), shell_type="auto", command_digest="test",
        ownership={"root_task_id": "main-task-test"}, completion_mode="detached",
    )
    job_id = job["job_id"]
    update_background_job(market.state.root, "alice", job_id, lambda current: {
        **current, "status": "failed", "execution_exit_unverified": True,
        "notification_enabled": False, "finished_at": "2000-01-01T00:00:00+00:00",
    })
    _cleanup_background_jobs(_jobs_dir(market.state.root, "alice"))
    assert read_background_job(market.state.root, "alice", job_id)["execution_exit_unverified"]
    assert http.post(path).json()["error"]["code"] == "resource_occupied"
    update_background_job(market.state.root, "alice", job_id, lambda current: {
        **current, "execution_exit_confirmed": True,
    })
    with market.state.db(write=True) as db:
        references.release_exited(market.state, db)
        assert db.execute("SELECT released_at FROM package_references WHERE run=?", (run,)).fetchone()[0]
    assert ok(http.post(path))["action"] == "uninstall"


@pytest.mark.parametrize("market_app", ["manual-resume"], indirect=True)
def test_package_occupancy_survives_host_exit_and_native_decision_resume(host):
    from run.cards import CardStore
    from run.conversation import iter_request_events
    from run.tools import DecisionStore, ToolRegistry

    http, market, _, _ = host
    _, raw = skill("decision-notes")
    task = install_zip(http, raw, "decision-sample")
    assert task["status"] == "succeeded"
    ident = task["store_task_id"]
    root = market.state.root
    run, session = "run_package_decision", "decision-pkg"
    code = """
from pathlib import Path
import sys
import threading
from run.cards import CardStore, IntegrationStore
from store.runtime import references
from store.runtime.service import Market
from web.schemas import PackageReferenceIntent

root, binding, run, session = sys.argv[1:]
root = Path(root)
task = "main-task-decision"
intent = PackageReferenceIntent(binding_id=binding, client_reference_id="decision-ref", expected_binding_revision=1)
ident, snapshots = references.acquire(Market(root), "alice", "web", session, run, task, [intent],
                                     cancel_event=threading.Event())
store = CardStore(root, "alice")
integration = IntegrationStore(store, "web", session, ident)
integration.start()
references.engine_started(root, "alice", run, ident)
store.append("web", session, ident, "user_text", {"text": "原始调研任务"}, level="initial")
integration.checkpoint_decisions({"run_id": run, "_agent_root_task_id": task, "_package_reference_snapshots": snapshots})
question, _ = integration.register_tool("question-call", {"name": "user_decision", "arguments": {
    "action": "ask", "mode": "wait", "title": "确认", "question": "是否继续？",
    "options": [{"id": "yes", "label": "继续"}, {"id": "no", "label": "停止"}],
}})
print(ident, question["execution_id"], flush=True)
sys.stdin.readline()
"""
    path = ALICE + f"/installations/{ident}/preview-uninstall"
    with subprocess.Popen(
        [sys.executable, "-c", code, str(root), ident, run, session], cwd=ROOT, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as peer:
        try:
            assert peer.stdout is not None
            integration_id, question_id = peer.stdout.readline().split()
            assert http.post(path).json()["error"]["code"] == "resource_occupied"
        finally:
            assert peer.stdin is not None
            peer.stdin.close()
        assert peer.wait(15) == 0
    store = CardStore(root, "alice")
    # The parent has confirmed its own child exited. Mark the durable owner as
    # lost explicitly: on slow Windows runners the OS PID query immediately
    # after wait() can still be temporarily inconclusive.
    with store.db(write=True) as db:
        db.execute("UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost' WHERE integration_id=?", (integration_id,))
    assert http.post(path).json()["error"]["code"] == "resource_occupied"
    DecisionStore(store).settle("web", session, question_id, status="answered", option_id="yes")
    assert http.post(path).json()["error"]["code"] == "resource_occupied"

    class Provider:
        def create(self, request):
            assert "capability_packages" in request.model_dump_json()
            assert http.post(path).json()["error"]["code"] == "resource_occupied"
            return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                                output=[MessageItem.text("assistant", "继续完成。", phase="final_answer")])

    events = list(iter_request_events({
        "user": "alice", "source": "web", "session_id": session, "prompt": "",
        "_resume_decision_integration": integration_id,
    }, root=root, provider_factory=lambda _: Provider(), tool_registry_factory=lambda *_: ToolRegistry({})))
    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert ok(http.post(path))["action"] == "uninstall"
    with market.state.db() as db:
        assert db.execute("SELECT released_at FROM package_references WHERE run=?", (run,)).fetchone()[0]
    cards = store.raw_page("web", session)
    assert len([card for card in cards if card.raw_kind == "tool_call"]) == 1
    assert len([card for card in cards if card.raw_kind == "user_text"]) == 1


def test_resource_gate_wait_is_cross_process_and_cancellable(tmp_path):
    from store.runtime.state import State

    state = State(tmp_path)
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from store.runtime.bindings import gate\n"
        "from store.runtime.state import State\n"
        "with gate(State(Path(sys.argv[1]))):\n"
        " print('locked', flush=True)\n"
        " sys.stdin.readline()\n"
    )
    with subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
        try:
            assert peer.stdout is not None
            assert peer.stdout.readline().strip() == "locked"
            with pytest.raises(StoreError) as busy:
                with bindings.gate(state, timeout=.15):
                    pytest.fail("不能越过另一进程持有的资源锁")
            assert busy.value.code == "resource_busy"
            stopped = threading.Event()
            with ThreadPoolExecutor() as pool:
                def wait():
                    with bindings.gate(state, cancel_event=stopped):
                        pytest.fail("取消后不能写入")
                pending = pool.submit(wait)
                stopped.set()
                with pytest.raises(StoreError) as cancelled:
                    pending.result(5)
                assert cancelled.value.code == "cancelled"
        finally:
            assert peer.stdin is not None
            peer.stdin.close()
        assert peer.wait(5) == 0
    with bindings.gate(state, timeout=.15):
        assert not (state.directory / "market.sqlite3").exists()


def test_refresh_empty_snapshot_ttl_and_failure_cooldown(host):
    http, market, _, peers = host
    peers.publish(SHOP)
    source = add(http)
    success = source["last_successful_at"]
    assert success and source["status"] == "ready" and source["has_snapshot"] and source["package_count"] == 0
    assert ok(http.post(ALICE + "/sources/refresh-due"))["results"][0]["outcome"] == "skipped"
    assert peers.requests == [SHOP]
    unsupported = "https://disabled.example.test/kemo-index.json"
    ok(http.post(ALICE + "/sources", json={"name": "Disabled", "enabled": False, "url": unsupported}))

    def age(field, seconds):
        value = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        with market.state.db(write=True) as db:
            db.execute("UPDATE sources SET value=json_set(value, ?, ?) WHERE user=? AND id=?",
                       ("$." + field, value, "alice", source["id"]))
        return value

    success = age("last_successful_at", 1801)
    age("last_attempted_at", 31)
    peers.documents[SHOP] = b'{"schema_version":1,"packages":null}'
    failed = ok(http.post(ALICE + "/sources/refresh-due"))["results"][0]
    assert failed["outcome"] == "failed"
    stale = failed["source"]
    assert stale["status"] == "stale" and stale["package_count"] == 0 and stale["has_snapshot"]
    assert stale["last_successful_at"] == success < stale["last_attempted_at"]
    assert ok(http.post(ALICE + "/sources/refresh-due"))["results"][0]["outcome"] == "skipped"
    peers.publish(SHOP, skill("recovered"))
    result = ok(http.post(ALICE + "/sources/refresh"))["results"]
    assert len(result) == 1 and result[0]["outcome"] == "refreshed"
    assert result[0]["source"]["status"] == "ready" and "last_error" not in result[0]["source"]
    assert peers.requests == [SHOP] * 3


@pytest.mark.parametrize("change", ["expired", "edited", "removed"])
def test_refresh_lease_deduplicates_and_fences_old_results(host, monkeypatch, change):
    http, market, _, peers = host
    peers.publish(SHOP, skill("first"))
    source = add(http)
    entered, release = threading.Event(), threading.Event()
    calls = []
    fresh, raced = skill("fresh"), skill("old-response")

    def fetch(url, _limit, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            entered.set()
            assert release.wait(8)
            row = raced[0]
        else:
            row = fresh[0]
        return dumps({"schema_version": 1, "packages": [row]}).encode(), url

    monkeypatch.setattr(network, "fetch", fetch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(market.catalog.refresh, "alice", source["id"])
        try:
            assert entered.wait(8)
            assert ok(http.post(ALICE + "/sources/refresh"))["results"][0]["outcome"] == "in_progress"
            assert calls == [SHOP]
            if change == "removed":
                ok(http.delete(f"{ALICE}/sources/{source['id']}"))
                expected = []
            elif change == "edited":
                ok(http.patch(f"{ALICE}/sources/{source['id']}", json={
                    "name": "Renamed", "url": SHOP, "enabled": True,
                }))
                expected = ["first"]
            else:
                with market.state.db(write=True) as db:
                    db.execute("UPDATE sources SET value=json_set(value,'$.refresh_started_at',?) WHERE id=?",
                               ("2000-01-01T00:00:00+00:00", source["id"]))
                assert ok(http.post(ALICE + "/sources/refresh"))["results"][0]["outcome"] == "refreshed"
                expected = ["fresh"]
        finally:
            release.set()
        assert first.result(timeout=8)["outcome"] == "changed"
    assert [item["id"] for item in ok(http.get(ALICE + "/catalog"))["packages"]] == expected


def test_partial_index_blocks_preview_and_queued_task_but_preserves_favorite_and_install(host):
    http, market, provider, peers = host
    a, b, c = (skill(name) for name in ("installed-note", "pending-note", "other-note"))
    peers.publish(SHOP, a, b, c)
    source = add(http)["id"]
    for package in (a, b):
        ok(http.post(ALICE + "/favorites", json={"source_id": source, "package_id": package[0]["id"]}))
    first = ok(preview(http, source, a[0]["id"]))
    installed = ok(submit(http, first["preview_id"], "install-before-stale"))["store_task_id"]
    assert wait_task(http, installed)["status"] == "succeeded"
    binding = ok(http.get(ALICE + "/installations"))["installations"][0]
    token = ok(preview(http, source, b[0]["id"]))["preview_id"]

    provider.entered.clear()
    provider.gate.clear()
    try:
        filler = ok(submit(http, ok(preview(http, source, c[0]["id"]))["preview_id"],
                           "active-while-refreshing"))["store_task_id"]
        assert provider.entered.wait(8)
        pending = ok(submit(http, token, "queued-before-stale"))["store_task_id"]
        token = ok(preview(http, source, b[0]["id"]))["preview_id"]
        # This publication is reachable; only its stale author's entries lack download authority.
        peers.documents[SHOP] = dumps({"schema_version": 1, "packages": [c[0]], "incomplete": True,
            "unavailable_packages": [{k: v for k, v in item[0].items() if k not in {"sha256", "package_url"}}
                                     for item in (a, b)]}).encode()
        assert ok(http.post(ALICE + "/sources/refresh"))["results"][0]["source"]["partial"]
        listing = {row["id"]: row for row in ok(http.get(ALICE + "/catalog"))["packages"]}
        assert listing[b[0]["id"]]["status"] == "unavailable"
        assert "status" not in listing[c[0]["id"]]
        assert preview(http, source, b[0]["id"]).json()["error"]["code"] == "source_unavailable"
        assert submit(http, token, "confirm-after-stale").json()["error"]["code"] == "permission_changed"
        assert ok(http.get(ALICE + "/installations"))["installations"][0]["source_state"] == "unavailable"
        assert all(row["source_state"] == "unavailable" for row in ok(http.get(ALICE + "/favorites"))["favorites"])
    finally:
        provider.gate.set()
    assert wait_task(http, filler)["status"] == "succeeded"
    assert wait_task(http, pending)["error_code"] == "permission_changed"

    peers.publish(SHOP, c)
    ok(http.post(ALICE + "/sources/refresh"))
    assert [row["id"] for row in ok(http.get(ALICE + "/catalog"))["packages"]] == [c[0]["id"]]
    assert all(row["source_state"] == "unlisted" for row in ok(http.get(ALICE + "/favorites"))["favorites"])
    install = next(row for row in ok(http.get(ALICE + "/installations"))["installations"] if row["id"] == binding["id"])
    assert install["status"] == "installed" and install["source_state"] == "unlisted"
    assert ok(http.post(f"{ALICE}/installations/{install['id']}/preview-uninstall"))["action"] == "uninstall"


@pytest.mark.skipif(sys.platform == "win32" and sys.version_info < (3, 13),
                    reason="Windows before Python 3.13 cannot create the restricted secret directory")
def test_web_market_roundtrip_uses_both_index_forms_and_real_ledger(host, monkeypatch):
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
    assert agent_input(provider.requests[0])["answers"] == agent_input(provider.requests[0])["sensitive"] == {}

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
    root = market.state.root
    for plugin in ("file", "subagent_dispatch", "user_decision"):
        shutil.copytree(ROOT / "plugins" / plugin, root / "plugins" / plugin, ignore=shutil.ignore_patterns("__pycache__"))
    path = root / "users/alice/user_config.yaml"
    config = yaml.safe_load(path.read_text("utf-8"))
    config["interactive_decisions"] = {"enabled": True}
    path.write_text(yaml.safe_dump(config), "utf-8")
    extra_config = "skills/local-fixture/config.yaml"
    install_input = []
    def configure(request):
        results = [item for item in request.input if isinstance(item, ToolResultItem)]
        if not results:
            install_input.append(agent_input(request))
            assert {"file", "subagent_dispatch", "user_decision"} <= {tool.name for tool in request.tools}
        if len(results) < 2:
            return InstallerProvider.create(provider, request)
        output: list[Item]
        if len(results) == 2:
            assert '"binding_id"' in results[-1].model_dump_json()
            output = [ToolCallItem(id="call_config", call_id="callid_config", name="file", arguments={
                "action": "write", "path": extra_config, "content": "key: " + install_input[0]["sensitive"]["key"],
            })]
        else:
            # A misbehaving model must not echo the literal into the public conclusion.
            output = [MessageItem.text("assistant", '{"summary":"配置已写入：' + SENSITIVE + '"}', phase="final_answer")]
        return KemoResponse(request_id=request.request_id, status=ResponseStatus.COMPLETED, model=request.model, output=output)
    with monkeypatch.context() as patch:
        patch.setattr(provider, "create", configure)
        key = ok(submit(http, token, "install-v1", survey=True))["store_task_id"]
        assert ok(submit(http, token, "install-v1", survey=True))["store_task_id"] == key
        installed = wait_task(http, key)
    assert installed["status"] == "succeeded", installed
    assert len(install_input) == 1 and install_input[0]["action"] == "install"
    assert install_input[0]["answers"] == {"unit": "custom-metric"} and install_input[0]["sensitive"] == {"key": SENSITIVE}
    assert yaml.safe_load((root / extra_config).read_text("utf-8")) == {"key": SENSITIVE}
    scope = "?source=store&session_id=store-alice"
    whitebox = ok(http.get(f"/api/users/alice/workspace/agents/{installed['agent_task_id']}{scope}"))["task"]
    assert whitebox["status"] == "completed"
    assert any(event.get("tool_name") == "store_manage" for event in whitebox["events"])
    assert any(event.get("tool_name") == "file" and event.get("tool_status") == "completed" for event in whitebox["events"])
    assert "Version 1.0.0" in (market.state.root / prepared["targets"][0] / "SKILL.md").read_text()
    config = market.state.directory / "users/alice/store_data/field-notes"
    assert yaml.safe_load((config / "config.yaml").read_text()) == {"unit": "custom-metric"}
    assert yaml.safe_load((config / "private/secrets.yaml").read_text()) == {"key": SENSITIVE}
    assert not list((market.state.directory / "users/alice/secrets").glob("*.yaml"))
    assert SENSITIVE not in dumps(whitebox)
    assert SENSITIVE.encode() not in (market.state.directory / "market.sqlite3").read_bytes()
    assert SENSITIVE.encode() not in TaskLedger(market.state.root, "alice").path.read_bytes()

    next_version = skill("field-notes", "1.1.0", survey=True, summary="Field Notes")
    peers.publish(SHOP, alpha, next_version)
    ok(http.post(f"{ALICE}/sources/{source}/refresh"))
    binding = next(item for item in ok(http.get(ALICE + "/installations"))["installations"]
                   if item["source_id"] == source and item["package_id"] == "field-notes")
    assert binding["available_version"] == "1.1.0"
    path = f"{ALICE}/installations/{binding['id']}"
    update = ok(http.post(path + "/preview-update"))
    key = ok(submit(http, update["preview_id"], "update", survey=True))["store_task_id"]
    assert wait_task(http, key)["status"] == "succeeded"
    updated = next(item for item in ok(http.get(ALICE + "/installations"))["installations"]
                   if item["id"] == binding["id"])
    assert updated["version"] == "1.1.0"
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
    assert all(a["tools"] == ["*"] for a in settings["agents"] if a["eligible"])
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
    assert any(agent_input(request)["sensitive"] == {"key": fresh_secret} for request in provider.requests
               if not any(isinstance(item, ToolResultItem) for item in request.input)) == has_secret_storage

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
    assert "trend" not in stats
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
    original = (root / "update.py").read_bytes()
    replacement = archive({"module.yaml": yaml.safe_dump(definition), "input.md": "导入样本",
                           "update.py": "def update():\n    return {'ok': True}\n"})
    preview_import = ok(http.post(
        "/api/users/alice/module-workspaces/sense/import/preview", params={"scope": "global"},
        files={"file": ("garden_monitor.zip", replacement)},
    ))
    assert preview_import["updating"]
    confirm = f"/api/users/alice/module-workspaces/install/{preview_import['import_id']}"
    intent = PackageReferenceIntent(binding_id=key, expected_binding_revision=1, client_reference_id="manual-import")
    run = "run_module_import"
    references.acquire(market, "alice", "web", "module-import", run, "main-task-module", [intent],
                       cancel_event=threading.Event())
    try:
        reply = http.post(confirm)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "resource_occupied"
        assert (root / "update.py").read_bytes() == original
    finally:
        references.worker_finished(market.state, "alice", run)
    reply = http.post(confirm)
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "resource_managed"
    assert (root / "update.py").read_bytes() == original
    assert not list((market.state.root / "tmp").glob("module-backup-garden_monitor-*"))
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
    with TestClient(reopened, base_url="http://localhost", client=("127.0.0.1", 51111)) as resumed:
        result = wait_task(resumed, pending)
        assert result["status"] == "interrupted_unknown"
        assert not result["can_retry"]
        assert resumed.post(f"{ALICE}/tasks/{pending}/retry").status_code == 409
    assert not (market.state.root / "users/alice/user_skills/user_create/pending").exists()


def test_backup_authentication_and_web_body_bounds(host):
    http, market, _, _ = host
    protected = create_app(root=market.state.root, auth_config=WebAuthConfig(access_token="market-test-token"))
    with TestClient(protected, base_url="http://localhost", client=("127.0.0.1", 51111)) as private:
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
