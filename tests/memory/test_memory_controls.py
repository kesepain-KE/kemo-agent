"""Adversarial writes and revocation at the last provider boundary (isolated profiles)."""
from contextlib import contextmanager
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from plugins.memory_manage.tool import run as manage
from run.config.prompt import build_prompt_bundle
from run.memory import MemoryStore, local_day, query_memory, update_catalog, utc_now
from provider.schema import ProviderError
from run.memory.evidence import bind_reference
from run.memory.sources import HistorySourceBatch
from tests.cards import test_runtime
from tests.cards.test_runtime import call, definition, response, run
from tests.type_assertions import require_present


root = test_runtime.root


def context(root, text):
    return dict(root=str(root), user="alice", memory_owner_text=text, memory_intent_current=True)


def pause(root):
    item, = query_memory(root, "alice")["matches"]
    update_catalog(root, "alice", action="pause", id=item["id"], revision=item["revision"])


def invoke(root, text, **args):
    manifest = Path(__file__).resolve().parents[2] / "plugins/memory_manage/plugin.yaml"
    schema = yaml.safe_load(manifest.read_text(encoding="utf8"))["legacy"]["input_schema"]
    tool = definition(root, manage, name="memory_manage", schema=schema)

    class Fake:
        calls = 0

        def create(self, request):
            self.calls += 1
            if self.calls == 1:
                return response(request, "", [call("memory_manage", memory_type="A", **args)])
            return response(request)

    fake = Fake()
    events = list(run(root, fake, text=text, tools=[tool]))
    assert events[-1].type == "done" and fake.calls == 2


@pytest.mark.parametrize("mode", ["forget", "pause"])
def test_control_cannot_be_bypassed_by_tool(root, mode):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "地址", "项目位于甲")
    if mode == "forget":
        assert store.forget("地址")
    else:
        pause(root)
    invoke(root, "只回顾，不修改", action="add", tier="seven_days",
           filename="地址" if mode == "forget" else "别名", content="项目位于甲")
    assert not query_memory(root, "alice")["matches"]
    assert "项目位于甲" not in build_prompt_bundle(root, "alice", {}).text
    store.create_fragment("seven_days", "其他", "乙")
    for name, body in (("地址", "丙"), ("别名", "项目位于甲")):
        with pytest.raises(PermissionError):
            manage("edit", tier="seven_days", filename="其他", new_filename=name, content=body,
                   memory_type="A", context=context(root, "只回顾"))
    assert require_present(store.get_entry("seven_days", "其他"))["content"] == "乙"


def batch(text):
    stamp = utc_now()
    day = local_day(stamp)
    return HistorySourceBatch(("web", "s", "generation"), day,
                              {1: ("card", 1, "user_text", "initial", day)}, {1: text}, {1: stamp.isoformat()})


def proposal(body, **kwargs):
    return dict(action="create", filename="安排", content=body, evidence=body, explicit=True,
                evidence_rounds=[1], memory_domain="fact") | kwargs


@pytest.mark.parametrize("body", ["今天临时使用 B", "仅今天用 B，不要永久保存", "今天用 B，不要长期记住",
                                  "仅本次用 B", "只在本次任务中记住 B"])
def test_temporary_intent_never_grants_passive_permanence(root, body):
    text = "请记住，" + body
    store = MemoryStore(root, "alice", {})
    with pytest.raises(PermissionError):
        manage("add", tier="permanent", filename="安排", content=body, memory_type="A",
               context=dict(context(root, text), memory_intent_current=False))
    for explicit in (True, False):
        result = store.upsert_candidates([proposal(body, explicit=explicit)], history_sources=batch(text))
        assert result["rejected"] == 1
    assert not store.load_all()


def test_negative_preference_is_not_a_storage_prohibition(root):
    body = "今后正式报告不要用表情"
    invoke(root, "请记住，" + body, action="add", tier="permanent", filename="报告", content=body)
    result = manage("get", tier="permanent", filename="报告", context=context(root, "查询"))
    assert result["content"] == body and result["id"] and result["revision"] == 1


def test_new_fact_cannot_replace_an_unrelated_permanent_row(root):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("permanent", "过敏须知", "对花生过敏")
    body = "正式报告用中文"
    text = "请记住，" + body
    item, = query_memory(root, "alice")["matches"]
    invoke(root, text, action="edit", tier="permanent", filename="过敏须知", content=body)
    assert require_present(store.get_entry("permanent", "过敏须知"))["content"] == "对花生过敏"
    from hashlib import sha256
    candidate = proposal(body, action="revise", expected_content_hash=sha256("对花生过敏".encode()).hexdigest(),
                         filename="过敏须知", memory_ref=item["memory_ref"],
                         expected_id=item["id"], expected_revision=item["revision"])
    assert store.upsert_candidates([candidate], history_sources=batch(text))["rejected"] == 1
    assert require_present(store.get_entry("permanent", "过敏须知"))["content"] == "对花生过敏"


def test_named_permanent_edit_checks_identity_and_revision(root):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("permanent", "报告", "正式报告用英文")
    item, = query_memory(root, "alice")["matches"]
    args: dict[str, Any] = dict(
        tier="permanent", filename="报告", content="正式报告用中文", memory_type="A",
        context=context(root, "之前那个报告呢？按最新的来"),
        id=item["id"], revision=item["revision"],
    )
    for bad in (dict(id="f999"), dict(revision=99), dict(new_filename="别名", id=None, revision=None),
                dict(context=dict(context(root, "请记住，正式报告用中文"), memory_intent_current=False))):
        with pytest.raises(PermissionError):
            invalid = args.copy()
            invalid.update(bad)
            manage("edit", **invalid)
    assert manage("edit", **args)["ok"]
    with pytest.raises(PermissionError):
        manage("edit", **args)
    assert require_present(store.get_entry("permanent", "报告"))["content"] == "正式报告用中文"


@pytest.mark.parametrize("mode", ["forget", "pause", "slot"])
def test_revoke_between_context_event_and_send(root, monkeypatch, mode):
    store = MemoryStore(root, "alice", {})
    marker = "MEMORY_MUST_NOT_REACH_PROVIDER"
    store.create_fragment("seven_days", "记忆", marker)
    assert marker in build_prompt_bundle(root, "alice", {}).text
    wires = []

    class Fake:
        def create(self, request):
            wires.append(request.model_dump_json())
            return response(request)

    @contextmanager
    def slot(*args, **kwargs):
        if mode == "slot" and store.locate("记忆"):
            store.forget("记忆")
        yield

    monkeypatch.setattr("run.conversation.provider_exchange.provider_request_slot", slot)
    windows = 0
    status = None
    for event in run(root, Fake()):
        status = event.type
        if event.type == "context_window":
            windows += 1
            if windows == 1 and mode != "slot":
                if mode == "pause":
                    pause(root)
                else:
                    assert store.forget("记忆")
    assert status == "done" and windows == 2
    assert len(wires) == 1 and marker not in wires[0]


def test_retry_cannot_resend_retired_prefix(root):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "地址", "REVOKE_DURING_BACKOFF")
    (root / "config" / "global_config.yaml").write_text(json.dumps({
        "provider_runtime": {"max_retries": 1}, "agents": {"output_reserve": 64},
    }), encoding="utf8")
    wires = []

    class Fake:
        def create(self, request):
            wires.append(request.model_dump_json())
            if len(wires) == 1:
                raise ProviderError("temporary", category="transport_error", retryable=True)
            return response(request)

    events = []
    for event in run(root, Fake()):
        events.append(event.type)
        if event.type == "retrying":
            assert store.forget("地址")
    assert events[-1] == "done" and len(wires) == 2
    assert "REVOKE_DURING_BACKOFF" in wires[0] and "REVOKE_DURING_BACKOFF" not in wires[1]


def test_continuous_revocations_are_bounded(root):
    store = MemoryStore(root, "alice", {})
    sent = []

    class Fake:
        def create(self, request):
            sent.append(request)
            return response(request)

    events = []
    for event in run(root, Fake()):
        events.append(event.type)
        if event.type == "context_window":
            assert len(events) < 15
            store.create_fragment("seven_days", str(len(events)), "窗口变化")
    assert not sent and events.count("context_window") == 3
    assert "error" in events


def test_permanent_candidate_uses_searched_snapshot_not_model_fields(root):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("permanent", "报告", "正式报告用英文")
    data = manage("search_many", tier="permanent", queries=[{"title": "报告"}],
                  include_content=True, context=context(root, "查询"))
    hit, = data["results"][0]["matches"]
    raw = proposal("正式报告用中文", action="revise", memory_ref=hit["memory_ref"], filename="报告",
                   expected_id="f500", expected_revision=99)
    candidate = bind_reference(raw, {hit["memory_ref"]: hit}, store)
    assert candidate["expected_id"] == hit["id"] and candidate["expected_revision"] == hit["revision"]
    sources = batch("请把永久记忆「报告」改为「正式报告用中文」。")
    for invalid in ({"expected_revision": 99}, {"expected_id": "f500"}):
        assert store.upsert_candidates([candidate | invalid], history_sources=sources)["rejected"] == 1
    assert store.upsert_candidates([candidate], history_sources=sources)["updated"] == ["报告.md"]
    assert require_present(store.get_entry("permanent", "报告"))["content"] == "正式报告用中文"
