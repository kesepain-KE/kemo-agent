"""Exercise the real private CardStream and a disposable memory DB. No live providers."""
import json
from codecs import BOM_UTF8
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agents.memory_temporary_important.executor import PAGE_REPAIR_LIMIT, execute
from cron.important_review import ImportantReview
from cron.system_tasks import execute_memory_review
from provider.protocol.enums import MessageRole
from provider.protocol.models import MessageItem, ProviderState, ReasoningItem, ToolCallItem, text_from_content
from run.agents import AgentCancelledError, AgentOutputError, AgentRunner, AgentRunResult, AgentTimeoutError
from run.agents.card_stream import SOURCE, agent_store
from run.config import load_config
from run.memory import MemoryStore, connection, contains_sensitive_credential, freeze, review_mode
from tests.agents.test_subagent_continuation import Provider
from tests.cards import test_runtime
from tests.memory.test_classification_coverage import proposal


root = test_runtime.root
TRIGGER = {"trigger": "periodic_scan"}
AGENT = "memory_temporary_important"


@pytest.fixture
def store(root):
    source = Path(__file__).resolve().parents[2]
    for directory in ("agents/memory_temporary_important", "plugins/skill_creater"):
        shutil.copytree(source / directory, root / directory, ignore=shutil.ignore_patterns("__pycache__"))
    return MemoryStore(root, "alice", load_config("alice", root))


def seed(store, count=1):
    for index in range(count):
        store.create_fragment("seven_days", f"场景{index}", f"新记录{index}", domain="state")


def run(store, provider, task_id="", **kwargs):
    runner = AgentRunner(store.root, store.user, config=store.config, provider_factory=lambda _: provider)
    return runner.run(AGENT, TRIGGER, task_id=task_id or f"agent-task-{uuid4().hex}", **kwargs)


def wire(request):
    return [(item.role, json.loads(text_from_content(item.content)))
            for item in request.input if isinstance(item, MessageItem)]


def answer(n, text="只记录经确认的偏好"):
    return {"segments": [{"text": text, "sources": [n]}]}


def test_scheduler_four_pages_use_their_own_sources_and_publish_once(store):
    seed(store, 123)
    rows, _ = freeze(store, review=True)
    expected = [rows[i:i + 40] for i in range(0, 123, 40)]
    assert [len(page) for page in expected] == [40, 40, 40, 3]
    history = []

    def respond(request):
        assert not request.tools
        inputs = wire(request)
        assert inputs[:-1] == history
        role, data = inputs[-1]
        n = len(history) // 2 + 1
        assert role == "user" and data == {
            **TRIGGER, "page": n, "pages": 4, "sources": expected[n - 1],
            "target_chars": 4800, "classification_only": False,
        }
        reply = {**answer(data["sources"][0]["id"], f"第{n}页"),
                 "proposals": [proposal(row["id"]) for row in data["sources"]]}
        history.extend([inputs[-1], ("assistant", reply)])
        return reply

    provider = Provider([respond] * 4)

    def tick():
        return execute_memory_review(store.root, store.user, trigger="periodic_scan", config=store.config,
                                     provider_factory=lambda _: provider, cancel_event=None, task_id="memory_periodic_scan")

    review = tick()
    assert review["status"] == "completed" and review["classification_applied"] == 123
    assert review["memory_update"]["covered"] == 123 and not review["memory_update"]["page_repairs"]
    assert ImportantReview(store.root, store.user).status() == "completed"
    status, _, body = store.important_view(enabled=True, budget=24000)
    assert body == "\n\n".join(f"[M{n}] 第{n}页" for n in range(1, 5))
    assert [s["sources"] for s in status["segments"]] == [[1], [41], [81], [121]]
    assert tick()["status"] == "unchanged" and len(provider.requests) == 4


def test_wrong_page_then_repair_keeps_progress_and_counts_each_request_once(store):
    seed(store, 41)
    task = "agent-task-" + "c" * 32
    provider = Provider([answer(1), answer(1, "不应写入"), answer(41)])
    result = run(store, provider, task)
    requests = [wire(req)[-1][1] for req in provider.requests]
    assert [p["page"] for p in requests] == [1, 2, 2]
    feedback = requests[2].pop("repair")
    assert requests[2] == requests[1] and feedback["allowed_ids"] == [41]
    assert feedback["code"] == "invalid_source_id" and feedback["attempt"] == 1
    assert "不应写入" not in str(feedback)
    assert result.metadata["important_memory_update"]["page_repairs"] == 1
    assert result.usage["provider_request_count"] == 3 and result.usage["total_tokens"] == 9
    assert "不应写入" not in store.important_view(enabled=True, budget=24000)[2]
    raw = agent_store(store.root, store.user, task).raw_page(SOURCE, task)
    assert [card.raw_kind for card in raw] == ["user_text", "agent_text"] * 3
    assert [card.raw_level for card in raw if card.raw_kind == "user_text"] == ["initial", "guidance", "guidance"]


def test_exhausted_page_is_not_published_or_cached_and_fresh_task_resumes(store):
    seed(store, 41)
    provider = Provider([answer(1)] * (2 + PAGE_REPAIR_LIMIT))
    with pytest.raises(AgentOutputError, match="2/2 .*render_segments:invalid_source_id") as error:
        run(store, provider)
    assert error.value.raw_text == "" and PAGE_REPAIR_LIMIT == 2
    assert len(provider.requests) == 4
    assert [wire(req)[-1][1]["repair"]["attempt"] for req in provider.requests[2:]] == [1, 2]
    assert not store.important_view(enabled=True, budget=24000)[2]
    with connection(store.root, store.user) as db:
        saved = json.loads(db.execute("SELECT value FROM memory_meta WHERE key='portrait_progress'").fetchone()[0])
        assert saved["pages"] == [answer(1)]
    later = Provider([answer(41)])
    result = run(store, later)
    assert result.metadata["important_memory_update"]["resumed_pages"] == 1
    assert wire(later.requests[0])[0][1]["page"] == 2
    assert result.usage["provider_request_count"] == 1
    assert len(store.important_view(enabled=True, budget=24000)[0]["segments"]) == 2


@pytest.mark.parametrize("bad, code", [
    ([MessageItem.text("assistant", "not JSON")], "invalid_json"),
    ({"segments": [{"text": "无来源"}]}, "invalid_segment"),
    ({"segments": [{"text": "空来源", "sources": []}]}, "missing_segment_sources"),
    (answer(True), "invalid_source_id"),
    ({"segments": [], "proposals": [proposal(2)]}, "invalid_source_id"),
    ({"segments": [], "proposals": [proposal(1), proposal(1)]}, "duplicate_proposal"),
    ({"segments": [], "proposals": [{"id": 1, "action": "delete"}]}, "invalid_action"),
    ({"segments": [], "proposals": [{"action": "link", "id": 1, "target": 1,
                                    "revision": 1, "target_revision": 7}]}, "invalid_revision"),
    ({"segments": [], "deferred": [{"id": 1, "revision": 999, "reason": "临时"}]}, "invalid_deferred"),
    ({"segments": [], "surprise": "other"}, "invalid_page_shape"),
])
def test_only_page_local_failures_get_a_retry(store, bad, code):
    seed(store)
    provider = Provider([bad, answer(1)])
    result = run(store, provider)
    assert len(provider.requests) == 2 and result.usage["total_tokens"] == 6
    assert wire(provider.requests[1])[-1][1]["repair"]["code"] == code
    assert result.metadata["retry_attempts"] == 1


def test_repair_cannot_overwrite_a_valid_view_in_classification_only_mode(store):
    seed(store)
    run(store, Provider([answer(1)]))
    assert review_mode(store) == "classification_only"
    previous = store.important_view(enabled=True, budget=24000)
    provider = Provider([answer(1, "不允许改写"), {"proposals": [proposal(1)]}])
    result = execute_memory_review(store.root, store.user, trigger="periodic_scan", config=store.config,
                                   provider_factory=lambda _: provider, cancel_event=None, task_id="memory_periodic_scan")
    assert result["status"] == "completed" and result["memory_update"]["page_repairs"] == 1
    assert all(wire(r)[-1][1]["classification_only"] for r in provider.requests)
    current = store.important_view(enabled=True, budget=24000)
    assert current[0]["revision"] == previous[0]["revision"] and current[2] == previous[2]


@pytest.mark.parametrize("reason, error", [
    ("cancel", AgentCancelledError), ("edit", AgentOutputError), ("timeout", AgentTimeoutError),
    ("permission_changed", AgentOutputError),
    ("unexpected", AgentOutputError),
])
def test_no_repair_after_boundary_or_unrelated_failure(store, reason, error):
    seed(store)
    stop = threading.Event()
    calls = []

    def model(request):
        calls.append(request)
        if reason == "cancel":
            stop.set()
        elif reason == "edit":
            store.edit_fragment("seven_days", "场景0", "发生修改")
        elif reason == "permission_changed":
            store.config.setdefault("memory", {})["portrait_sources"] = []
        elif reason == "timeout":
            raise AgentTimeoutError("timeout")
        else:
            raise AgentOutputError("other output failure")
        return AgentRunResult(agent=AGENT, raw_text="", model="mock", usage={}, data=answer(99))

    with pytest.raises(error) as failure:
        execute(SimpleNamespace(runner=store, run_model=model, cancel_event=stop), TRIGGER)
    if reason in {"edit", "permission_changed"}:
        assert "portrait_conflict" in str(failure.value)
    assert len(calls) == 1 and not store.important_view(enabled=True, budget=24000)[2]


def test_global_limit_is_not_a_page_retry(store):
    seed(store)
    store.config.setdefault("memory", {})["important_memory_output_max_chars"] = 10
    provider = Provider([answer(1, "甲" * 20)])
    with pytest.raises(AgentOutputError, match="global_output_limit"):
        run(store, provider)
    assert len(provider.requests) == 1 and not store.important_view(enabled=True, budget=24000)[2]


@pytest.mark.parametrize("value", [
    f"api_key = {'abcdef' + '1234567890'}", "password: hunter2!", "token=eyJhbGciOiJIUzI1NiJ9.payload.signature",
    "sk-1234567890abcdef", "-----BEGIN PRIVATE KEY-----", "密码是“aB3xK9mQ2pL8”",
    "验证码是 9876", "口令：密钥为 abc1234", "密码是好好学习", "密码=敏感信息",
    "不记密钥”为边界。密码是 aB3xK9mQ2pL8", "请勿保存 API key: abcdef1234",
])
def test_real_assignments_remain_blocked(value):
    assert contains_sensitive_credential(value)


@pytest.mark.parametrize("value", [
    "不记密钥", "密钥管理以安全为边界", "记忆只记位置与机制、不记密钥”为边界。kemo-agent",
    "密码是敏感信息", "token 仅保存引用位置", "请勿保存 API key", "不保存密码", "密钥为边界。",
])
def test_principles_are_not_assignments(value):
    assert not contains_sensitive_credential(value)


def test_chinese_principles_survive_raw_json_and_published_view(store):
    seed(store)
    text = "记忆只记位置与机制、不记密钥”为边界。kemo-agent 的密码是敏感信息"
    run(store, Provider([answer(1, text)]))
    assert text in store.important_view(enabled=True, budget=24000)[2]


@pytest.mark.parametrize("mode", ["text", "malformed", "structured", "escaped"])
def test_suspected_secret_never_reaches_cards_repair_or_errors(store, mode):
    seed(store)
    task = "agent-task-" + "e" * 32
    marker = "example-private-value-91"
    payload = answer(1, f"密码是“{marker}”")
    if mode == "structured":
        reply = [ToolCallItem(id="call_submit", call_id="callid_submit",
                              name="submit_structured_output", arguments=payload)]
    elif mode == "malformed":
        reply = [MessageItem.text("assistant", f"not JSON; token={marker}")]
    elif mode == "escaped":
        reply = [MessageItem.text("assistant", json.dumps(payload, ensure_ascii=True))]
    else:
        reply = payload
    provider = Provider([reply])
    events = []
    with pytest.raises(AgentOutputError, match="1/1 .*sensitive_payload") as failure:
        run(store, provider, task, structured_output_tool=mode == "structured", event_callback=events.append)
    assert len(provider.requests) == 1 and not failure.value.raw_text
    assert marker not in str(failure.value) and marker not in repr(events)
    raw = agent_store(store.root, store.user, task).raw_page(SOURCE, task)
    assert [c.raw_kind for c in raw] == ["user_text"] and marker not in raw[0].raw_payload_json
    assert not store.important_view(enabled=True, budget=24000)[2]


@pytest.mark.parametrize("mode", [
    "content", "summary", "metadata", "state", "split", "fallback", "structured", "malformed",
])
def test_sensitive_reasoning_stops_before_next_page_or_repair(store, mode):
    seed(store, 41)
    task = "agent-task-" + "9" * 32
    marker = "example-private-value-91"
    secret = f"密码是“{marker}”"
    thoughts = [ReasoningItem(id="rs_first", content=secret)]
    if mode == "summary":
        thoughts = [ReasoningItem(id="rs_first", summary=secret, content="普通推理")]
    elif mode in {"metadata", "state"}:
        state = ProviderState(kind="opaque", provider="fixture", version=secret if mode == "metadata" else "1",
                              data=secret if mode == "state" else "opaque-fixture")
        thoughts = [ReasoningItem(id="rs_first", provider_state=state)]
    elif mode in {"split", "fallback"}:
        thoughts = [ReasoningItem(id="rs_first", content="密码"),
                    ReasoningItem(id="rs_next", summary=secret[2:]) if mode == "fallback"
                    else ReasoningItem(id="rs_next", content=secret[2:])]
    if mode == "structured":
        reply = ToolCallItem(id="call_submit", call_id="callid_submit",
                             name="submit_structured_output", arguments=answer(1))
    else:
        reply = MessageItem.text("assistant", "not JSON" if mode == "malformed" else json.dumps(answer(1)))
    provider = Provider([[*thoughts, reply], answer(1), answer(41)])
    events = []
    with pytest.raises(AgentOutputError, match="1/2 .*sensitive_payload") as failure:
        run(store, provider, task, structured_output_tool=mode == "structured", event_callback=events.append)
    assert failure.value.stage == "sensitive" and not failure.value.raw_text
    assert marker not in str(failure.value) and marker not in repr(events)
    assert len(provider.requests) == 1
    raw = agent_store(store.root, store.user, task).raw_page(SOURCE, task)
    assert [card.raw_kind for card in raw] == ["user_text"]
    assert not store.important_view(enabled=True, budget=24000)[2]


@pytest.mark.parametrize("during_repair", [False, True])
def test_sensitive_reasoning_on_second_page_preserves_only_valid_progress(store, during_repair):
    seed(store, 41)
    task = "agent-task-" + "8" * 32
    marker = "example-private-value-91"
    unsafe = [ReasoningItem(id="rs_unsafe", content=f"密码是“{marker}”"),
              MessageItem.text("assistant", json.dumps(answer(41 if during_repair else 1)))]
    steps = [answer(1), answer(1)] if during_repair else [answer(1)]
    provider = Provider([*steps, unsafe, answer(41)])
    with pytest.raises(AgentOutputError, match="2/2 .*sensitive_payload"):
        run(store, provider, task)
    assert len(provider.requests) == len(steps) + 1
    assert all(marker not in req.model_dump_json() for req in provider.requests)
    raw = agent_store(store.root, store.user, task).raw_page(SOURCE, task)
    assert [c.raw_kind for c in raw] == ["user_text", "agent_text"] * len(steps) + ["user_text"]
    assert not store.important_view(enabled=True, budget=24000)[2]
    with connection(store.root, store.user) as db:
        saved = json.loads(db.execute("SELECT value FROM memory_meta WHERE key='portrait_progress'").fetchone()[0])
    assert saved["pages"] == [answer(1)] and marker not in str(saved)
    later = Provider([answer(41)])
    assert run(store, later).metadata["important_memory_update"]["resumed_pages"] == 1
    assert len(later.requests) == 1 and marker not in later.requests[0].model_dump_json()


def test_safe_reasoning_still_replays_during_review(store):
    seed(store, 41)
    state = ProviderState(kind="encrypted", provider="fixture", data="opaque-fixture")
    thought = ReasoningItem(id="rs_safe", summary="不记密钥", content="密码是敏感信息", provider_state=state)
    provider = Provider([[thought, MessageItem.text("assistant", json.dumps(answer(1)))], answer(1), answer(41)])
    result = run(store, provider)
    assert result.metadata["important_memory_update"]["page_repairs"] == 1
    assert result.usage["provider_request_count"] == len(provider.requests) == 3
    for request in provider.requests[1:]:
        replay, = [item for item in request.input if isinstance(item, ReasoningItem)]
        assert (replay.summary, replay.content, replay.provider_state) == (thought.summary, thought.content, state)


def test_extraction_keeps_its_own_evidence_window_and_receipt_per_page(store):
    from run.memory.work import WorkLedger

    for rel in ("agents/self_improve", "plugins/memory_manage"):
        shutil.copytree(Path(__file__).resolve().parents[2] / rel, store.root / rel,
                        ignore=shutil.ignore_patterns("__pycache__"))
    store.config.setdefault("memory", {})["extraction_input_tokens"] = 600
    provider = Provider([{"candidates": []}] * 6)
    runner = AgentRunner(store.root, store.user, config=store.config, provider_factory=lambda _: provider)
    rounds = [{"round": n, "messages": [{"role": "user", "content": f"项目{n}" + "用户主题。" * 42}]}
              for n in (1, 2, 3)]
    result = runner.run("self_improve", {"trigger": "context_compression", "rounds": rounds})
    batches = [wire(req) for req in provider.requests]
    assert len(batches) > 1
    assert [len(batch) for batch in batches] == [1] * len(batches)
    assert [batch[0][1]["extraction_page"] for batch in batches] == list(range(len(batches)))
    receipt = WorkLedger(store.root, store.user).require(result.metadata["extraction_work_key"])["payload"]["usage"]
    for usage in (receipt, result.usage):
        assert usage["provider_request_count"] == len(batches)
        assert usage["total_tokens"] == len(batches) * 3


def test_transport_retry_preserves_the_failed_page_and_repair_budget(store, monkeypatch):
    from run.agents import AgentProviderError

    seed(store, 41)
    task = "agent-task-" + "7" * 32
    monkeypatch.setattr("run.agents.runner._agent_retry_delay_seconds", lambda *args: 0)
    unavailable = AgentProviderError("transient", category="connection_error", retryable=True)
    provider = Provider([answer(1), answer(1), unavailable, answer(1), answer(41)])
    result = run(store, provider, task)
    sent = [wire(req)[-1][1] for req in provider.requests]
    assert [p["page"] for p in sent] == [1, 2, 2, 2, 2]
    assert [p.get("repair", {}).get("attempt", 0) for p in sent] == [0, 0, 1, 1, 2]
    assert wire(provider.requests[2]) == wire(provider.requests[3])
    raw = agent_store(store.root, store.user, task).raw_page(SOURCE, task)
    assert sum(c.raw_kind == "user_text" for c in raw) == 4
    assert result.metadata["important_memory_update"]["page_repairs"] == 2
    assert result.metadata["retry_attempts"] == 2
    assert result.usage["provider_request_count"] == 4 and result.usage["total_tokens"] == 12


def test_transport_retry_does_not_replay_outdated_authorization(store, monkeypatch):
    from run.agents import AgentProviderError

    seed(store)
    monkeypatch.setattr("run.agents.runner._agent_retry_delay_seconds", lambda *args: 0)

    def changed(request):
        store.edit_fragment("seven_days", "场景0", "不再有效")
        raise AgentProviderError("transient", category="connection_error", retryable=True)

    provider = Provider([changed])
    with pytest.raises(AgentOutputError, match="resume:portrait_conflict"):
        run(store, provider)
    assert len(provider.requests) == 1 and not store.important_view(enabled=True, budget=24000)[2]


def test_refuse_tools_before_receipts_or_side_effects(store, monkeypatch):
    seed(store)
    task = "agent-task-" + "6" * 32
    monkeypatch.setattr("run.agents.model_loop.execute_tool", lambda *a, **kw: pytest.fail("unexpected write"))
    provider = Provider([[ToolCallItem(id="call_test", call_id="callid_test", name="skill_creater",
                                       arguments={"action": "create"})]])
    with pytest.raises(AgentOutputError, match="只读 JSON"):
        run(store, provider, task)
    assert len(provider.requests) == 1 and not provider.requests[0].tools
    assert [c.raw_kind for c in agent_store(store.root, store.user, task).raw_page(SOURCE, task)] == ["user_text"]


def test_raw_policy_at_json_end_and_foreign_numbers(store):
    seed(store)
    run(store, Provider([answer(1, "密码是敏感信息")]))
    assert contains_sensitive_credential("密码是敏感信息。令牌为 secret-value")
    assert contains_sensitive_credential("不记密钥”为边界。api_key=secret-value")


@pytest.mark.parametrize("structured", [False, True])
def test_review_normalizes_only_unambiguous_forms_without_an_extra_request(store, structured):
    seed(store, 2)
    data = {"segments": [{"text": "保留这个 001", "sources": "1"}],
            "proposals": [{**proposal(1), "id": "1", "revision": "1"},
                          {"action": "link", "id": "1", "revision": "1", "target": "2",
                           "target_revision": "1", "kind": "related"}], "deferred": None}
    reply = [ToolCallItem(id="call_submit", call_id="callid_submit",
                          name="submit_structured_output", arguments=data)] if structured else data
    provider = Provider([reply, answer(1)])
    result = run(store, provider, structured_output_tool=structured)
    update = result.metadata["important_memory_update"]
    assert len(provider.requests) == result.usage["provider_request_count"] == 1
    assert update["classification_applied"] == 1 and update["page_repairs"] == 0
    assert update["normalized_pages"] == 1
    assert result.data["segments"][0]["sources"] == [1]
    assert data["segments"][0]["sources"] == "1" and data["deferred"] is None
    assert store.important_view(enabled=True, budget=24000)[2] == "[M1] 保留这个 001"
    with connection(store.root, store.user) as db:
        assert db.execute("SELECT count(*) FROM memory_links").fetchone()[0] == 1


def test_review_recovers_trailing_commas_without_editing_strings(store):
    seed(store)
    text = '保留 ,} 和 ,] 以及 "引号" 和反斜线\\'
    body = '{"segments":[{"text":' + json.dumps(text, ensure_ascii=False) + ',"sources":[1, ],},],}'
    provider = Provider([[MessageItem.text("assistant", BOM_UTF8.decode() + body)], answer(1)])
    result = run(store, provider)
    assert len(provider.requests) == 1 and result.data == answer(1, text)
    assert store.important_view(enabled=True, budget=24000)[2] == "[M1] " + text


@pytest.mark.parametrize("raw", [
    '{"segments":[],"segments":[]}', '{"segments":[{"text":"甲","text":"乙","sources":[1]}]}',
    '{"segments":[,]}', '{"segments":[{"text":"甲","sources":[1,,]}]}', '{"segments":[]} {}',
])
def test_ambiguous_json_is_never_silently_rewritten(store, raw):
    seed(store)
    provider = Provider([[MessageItem.text("assistant", raw)], answer(1)])
    result = run(store, provider)
    assert len(provider.requests) == 2 and result.metadata["important_memory_update"]["page_repairs"] == 1
    assert wire(provider.requests[-1])[-1][1]["repair"]["code"] == "invalid_json"


@pytest.mark.parametrize("bad_id", [
    "01", "+1", "1.0", "1e0", "１", pytest.param("1" * 5000, id="oversized"), 1.0, True, "41",
])
def test_normalization_never_guesses_an_id_or_grants_another_page(store, bad_id):
    seed(store)
    provider = Provider([answer(bad_id), answer(1)])
    run(store, provider)
    feedback = wire(provider.requests[1])[-1][1]["repair"]
    assert feedback["code"] == "invalid_source_id" and "segments[0].sources" in feedback["instruction"]


@pytest.mark.parametrize("target, kind", [(1, "related"), (2, "replacement")])
def test_invalid_links_are_repaired_before_page_checkpoint(store, target, kind):
    seed(store, 41)
    bad = {**answer(1), "proposals": [{"action": "link", "id": 1, "revision": 1, "target": target,
                                       "target_revision": 1, "kind": kind}]}
    provider = Provider([bad, answer(1), answer(41)])
    result = run(store, provider)
    inputs = [wire(req)[-1][1] for req in provider.requests]
    assert [page["page"] for page in inputs] == [1, 1, 2]
    assert inputs[1]["repair"]["code"] == "invalid_link"
    assert "proposals[0]" in inputs[1]["repair"]["instruction"]
    assert result.usage["total_tokens"] == 9 and result.metadata["important_memory_update"]["page_repairs"] == 1
    with connection(store.root, store.user) as db:
        assert not db.execute("SELECT 1 FROM memory_links").fetchone()


def test_reasoning_only_completion_uses_current_page_budget_without_replay(store):
    seed(store, 41)
    thought = ReasoningItem(id="rs_empty", summary="未完成的临时草稿")
    provider = Provider([answer(1), [thought], answer(1), answer(41)])
    result = run(store, provider)
    inputs = [wire(req)[-1][1] for req in provider.requests]
    assert [p["page"] for p in inputs] == [1, 2, 2, 2]
    assert inputs[2]["repair"]["code"] == "empty_output" and inputs[3]["repair"]["attempt"] == 2
    assert all("未完成的临时草稿" not in req.model_dump_json() for req in provider.requests)
    assert result.usage["provider_request_count"] == 4 and result.usage["total_tokens"] == 12


def test_reasoning_only_cannot_reset_repair_budget(store):
    seed(store)
    provider = Provider([[ReasoningItem(id="rs_empty", content="未完成")]] * 3 + [answer(1)])
    with pytest.raises(AgentOutputError, match="empty_output"):
        run(store, provider)
    assert len(provider.requests) == 3 and not store.important_view(enabled=True, budget=24000)[2]


def test_explicit_refusal_is_not_an_empty_output_retry(store):
    seed(store)
    provider = Provider([[MessageItem(id="msg_stop", role=MessageRole.ASSISTANT, refusal="拒绝")], answer(1)])
    with pytest.raises(AgentOutputError, match="明确拒绝"):
        run(store, provider)
    assert len(provider.requests) == 1 and not store.important_view(enabled=True, budget=24000)[2]


def test_normalization_does_not_invent_revision_or_discard_work(store):
    seed(store, 3)
    missing = proposal("1")
    missing.pop("revision")
    provider = Provider([{**answer("1"), "proposals": [missing, {**proposal("2"), "revision": "3"}],
                          "deferred": [{"id": "3", "revision": "1", "reason": "资料不足"}]}])
    report = run(store, provider).metadata["important_memory_update"]
    assert report["classification_pending"] == 3 and report["classification_deferred"] == 1
    assert report["classification_applied"] == 0 and report["classification_failed"] == 2


def test_normalization_keeps_canonical_checkpoint_and_does_not_replay_paid_page(store):
    seed(store, 41)
    page = {"segments": [{"text": "已确认", "sources": 1}], "deferred": None}
    provider = Provider([page, answer("1"), answer("1"), answer("1")])
    with pytest.raises(AgentOutputError, match="2/2 .*invalid_source_id"):
        run(store, provider)
    with connection(store.root, store.user) as db:
        saved = json.loads(db.execute("SELECT value FROM memory_meta WHERE key='portrait_progress'").fetchone()[0])
    assert saved["pages"] == [{**answer(1, "已确认"), "deferred": []}]
    later = Provider([answer("41")])
    result = run(store, later)
    assert result.metadata["important_memory_update"]["resumed_pages"] == 1
    assert result.usage["provider_request_count"] == len(later.requests) == 1
    assert wire(later.requests[0])[-1][1]["page"] == 2


def test_cleaned_json_still_checks_decoded_secrets_before_storage(store):
    seed(store)
    task = "agent-task-" + "5" * 32
    marker = "fixture-private-guard"
    raw = json.dumps(answer(1, f"密码是“{marker}”"), ensure_ascii=True)[:-1] + ",}"
    provider = Provider([[MessageItem.text("assistant", raw)], answer(1)])
    with pytest.raises(AgentOutputError, match="sensitive_payload") as error:
        run(store, provider, task)
    assert not error.value.raw_text and marker not in str(error.value)
    assert len(provider.requests) == 1
    assert [c.raw_kind for c in agent_store(store.root, store.user, task).raw_page(SOURCE, task)] == ["user_text"]


def test_data_only_repair_is_not_enabled_for_general_model_output():
    from run.agents.model_output import parse_final_text

    with pytest.raises(AgentOutputError):
        parse_final_text('{"a":1,}', {"type": "object"})


@pytest.mark.parametrize("tail", ["[1,]}]}", "[1],}]}", "[1]}],}"])
def test_review_prose_trailing_commas_preserve_text(store, tail):
    seed(store)
    text = '原文 ,} 和 ,] 保留 "引号"、反斜线\\'
    raw = '结果如下：\n{"segments":[{"text":' + json.dumps(text, ensure_ascii=False) + ',"sources":' + tail
    provider = Provider([[MessageItem.text("assistant", raw + "\n以上。")], answer(1)])
    result = run(store, provider)
    assert result.data == answer(1, text)
    assert len(provider.requests) == 1 and result.metadata["important_memory_update"]["page_repairs"] == 0


def test_review_prose_cleanup_stops_at_first_container():
    from run.agents.contracts import _clean_data_json

    prefix = '说明中有未配对的 "，结果如下：'
    suffix = ' 以下不是当前对象：{"x":[2,],}'
    assert _clean_data_json(prefix + '{"a":[1,],}' + suffix) == prefix + '{"a":[1]}' + suffix


@pytest.mark.parametrize("raw", [
    '{"a":1,} {"b":2,}', '{"a":,}', '{"a":[1,,]}', '{"a":1,"a":2,}', '{"a":{"b":1,}',
])
def test_review_prose_rejects_ambiguous_json(raw):
    from run.agents.model_output import parse_final_text

    with pytest.raises(AgentOutputError) as error:
        parse_final_text("结果如下：" + raw, {"type": "object"}, data_only=True)
    assert error.value.stage == "json_parse"


def test_review_bom_classification_and_body():
    from run.agents.model_output import parse_final_text

    bom = BOM_UTF8.decode()
    schema = {"type": "object"}
    for value in (bom, " \n" + bom + "\t"):
        with pytest.raises(AgentOutputError) as error:
            parse_final_text(value, schema, data_only=True)
        assert error.value.stage == "empty_output" and not error.value.raw_text
    assert parse_final_text(bom + '{"segments":[]}', schema, data_only=True) == {"segments": []}
    with pytest.raises(AgentOutputError) as invalid:
        parse_final_text(bom + "not JSON", schema, data_only=True)
    assert invalid.value.stage == "json_parse"


def test_review_bom_shares_repair_budget(store):
    seed(store)
    blank = [MessageItem.text("assistant", BOM_UTF8.decode())]
    provider = Provider([blank, answer(2), blank, answer(1)])
    with pytest.raises(AgentOutputError, match="empty_output"):
        run(store, provider)
    feedback = [wire(req)[-1][1]["repair"] for req in provider.requests[1:]]
    assert [(f["attempt"], f["code"]) for f in feedback] == [(1, "empty_output"), (2, "invalid_source_id")]
    assert len(provider.requests) == 3 and not store.important_view(enabled=True, budget=24000)[2]
