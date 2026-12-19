"""R9.1: request acceptance, guidance and RAW ordering across batches."""
from dataclasses import replace
from datetime import timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from threading import Event
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from plugins.memory_manage.tool import run as manage
from provider.protocol.errors import CapabilityError
from run.cards import CardStore, IntegrationStore
from run.cards.assembly import DynamicTail, RequestSnapshot
from run.conversation import GuidanceInput, GuidanceMailbox
from run.conversation.native_fidelity import NativeFidelity
from run.engine import iter_request_events
from run.memory import MemoryStore, local_day, query_memory, utc_now
from run.memory.sources import HistorySourceBatch
from run.memory.store import connection
from tests.cards.test_runtime import call, definition, response, root, run
from tests.core.test_automatic_chat_runtime import workspace
from tests.memory.test_memory_controls import context, pause
from tests.provider.test_chat_profiles import response as native_response
from tests.type_assertions import http_headers


@pytest.mark.parametrize("action", ["forget", "pause", "edit", "unchanged", "cancel", "twice"])
def test_retry_uses_only_accepted_native_state(tmp_path, action):
    cfg = workspace(tmp_path, "deepseek-flash", stream=False)
    cfg["provider"]["kemo_context_fidelity"] = True
    failures = 2 if action == "twice" else 1
    cancel = Event()
    cfg["provider_runtime"] = {"max_retries": failures}
    cfg["todo"] = {"enabled": False}
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    store = MemoryStore(tmp_path, "alice", cfg)
    store.create_fragment("seven_days", "计划", "BEFORE_RETRY")
    sent = []

    def endpoint(request, **_):
        sent.append(request.data)
        if len(sent) <= failures:
            raise HTTPError(request.full_url, 503, "unavailable", http_headers({}),
                            BytesIO(b'{"error":{"message":"busy","retryable":true}}'))
        return native_response({"content": "OK"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint), patch("provider.retry.RetryManager.delay", return_value=0):
        events = []
        for event in iter_request_events({"user": "alice", "source": "web", "session_id": "retry",
                                          "prompt": "hello"}, root=tmp_path, cancel_event=cancel):
            events.append(event)
            if event.type == "retrying":
                if action == "cancel":
                    cancel.set()
                elif action == "forget":
                    assert store.forget("计划")
                elif action == "pause":
                    pause(tmp_path)
                elif action == "edit":
                    store.edit_fragment("seven_days", "计划", "AFTER_RETRY")
    assert sum(e.type == "retrying" for e in events) == failures
    if action == "cancel":
        assert len(sent) == 1 and events[-1].metadata["status"] == "cancelled"
        with CardStore(tmp_path, "alice").db() as db:
            assert not db.execute("SELECT 1 FROM card_native_checkpoints").fetchone()
        return
    assert events[-1].type == "done" and not events[-1].error, events[-1].error
    assert not any(e.metadata.get("native_transition") for e in events if e.type == "context_window")
    assert len(sent) == failures + 1 and b"BEFORE_RETRY" in sent[0]
    assert (b"BEFORE_RETRY" in sent[-1]) == (action in {"unchanged", "twice"})
    assert (b"AFTER_RETRY" in sent[-1]) == (action == "edit")


QUESTION = "GPT 问我，我习惯了那个表情 ☚⍢⃝☚，是不是以后每句话都要带？"
TEMP = "仅本次使用方案 B，不要长期保留，帮我跑一下测试"
GUIDE = "顺便帮我整理一下"


@pytest.mark.parametrize("prompt,guide", [
    (TEMP, GUIDE), (QUESTION, GUIDE), ("有人说我喜欢 B", GUIDE),
    (QUESTION, "请记住我喜欢 C"), ("本次不记", "新要求呢？"), ("只读检查", "然后呢？补上标签"),
])
def test_main_operation_does_not_reparse_prompt_or_guidance(root, prompt, guide):
    body = "已核实的资料"
    mailbox = GuidanceMailbox()

    def work():
        assert mailbox.offer(GuidanceInput(id="guide", text=guide))[0]
        return {"ok": True}

    class Fake:
        count = 0

        def create(self, request):
            self.count += 1
            if self.count == 1:
                return response(request, "", [call("work")])
            if self.count == 2:
                return response(request, "", [call("memory_manage", call_id="callid_b", action="add",
                    tier="seven_days", filename="约定", content=body, memory_type="A")])
            return response(request)

    events = list(run(root, Fake(), text=prompt, tools=[
        definition(root, manage, name="memory_manage"), definition(root, work)], _guidance_queue=mailbox))
    assert events[-1].type == "done" and any(e.type == "guidance_applied" for e in events)
    assert [m["snippet"] for m in query_memory(root, "alice")["matches"]] == [body]


@pytest.mark.parametrize("before,after,changed", [
    ([], ["M1"], True), (["M1"], [], True), (["M1"], ["M2"], True),
    (["M1"], ["M1", "M2"], True), (["M1", "M2"], ["M2"], True),
    (["M1", "M2"], ["M2", "M1"], False), (["M1"], ["M1"], False),
])
def test_invalid_memory_is_a_complete_set(root, before, after, changed):
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s")
    IntegrationStore(cards, "web", "s", "i").start()
    cards.append("web", "s", "i", "user_text", {"text": "hello"}, level="initial")

    def snapshot(tags):
        tail = DynamicTail(json.dumps({"memory_version": 7, "invalid_memory": tags}))
        return RequestSnapshot(cards.snapshot("web", "s"), "fixed", tail, "[]")

    native = NativeFidelity("i")
    native.last_tail = snapshot(before).dynamic_tail
    native.sent_tails[1] = [native.last_tail]
    if changed:
        with pytest.raises(CapabilityError, match="memory_prefix_changed"):
            native.project(snapshot(after))
    else:
        native.project(snapshot(after))


def test_warning_portrait_not_reused_as_rebuild_material(root):
    from run.memory.portrait import freeze
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "source", "OLD")
    store.set_important_view_sources(["source.md"])
    (root / "users/alice/memory_temporary_important.md").write_text("OLD_PROFILE", "utf8")
    store.edit_fragment("seven_days", "source", "NEW")
    status, _, prompt = store.important_view(enabled=True, budget=20000)
    assert "source_changed" in status["reason_codes"] and "OLD_PROFILE" in prompt
    result = manage("get", tier="important", context=dict(context(root, ""), agent="memory_temporary_important"))
    assert result["rebuild_required"] and not result["content"] and not result["entries"]
    assert [row["content"] for row in freeze(store)[0]] == ["NEW"]


def evidence(root, seq, instant, body, *, precise=True, session="s", generation="g", batch=None):
    day = local_day(instant)
    batch = batch or HistorySourceBatch(("web", session, generation), day,
                               {seq: (f"card-{seq}", seq, "user_text", "initial", day)}, {seq: body},
                               {seq: instant.isoformat()} if precise else {})
    item = dict(action="create", filename="地点", content=body, evidence_rounds=[seq])
    matches = query_memory(root, "alice")["matches"]
    if matches:
        row, = matches
        item.update(action="revise", memory_ref=row["memory_ref"], expected_id=row["id"],
                    expected_revision=row["revision"], expected_content_hash=sha256(row["snippet"].encode()).hexdigest())
    return MemoryStore(root, "alice", {}).upsert_candidates([item], history_sources=batch)


@pytest.mark.parametrize("mode", ["date", "same", "alias", "session", "generation"])
def test_unordered_revision_cannot_rewrite(root, mode):
    instant = utc_now().replace(microsecond=0)
    assert evidence(root, 2, instant, "乙")["created"]
    t = instant.astimezone(timezone(timedelta(hours=8))) if mode == "alias" else instant
    result = evidence(root, 3, t, "甲", precise=mode != "date",
                      session="other" if mode == "session" else "s", generation="new" if mode == "generation" else "g")
    assert result["rejected"] == 1 and result["rejection_reasons"][0]["reason"] == "stale_evidence"
    with connection(root, "alice") as db:
        assert tuple(db.execute("SELECT content,evidence_at FROM memory_fragments").fetchone()) == ("乙", instant.isoformat())


def test_verified_raw_order_breaks_ties_only_in_same_sequence(root):
    from run.memory.sources import capture_history_sources
    from run.memory.evidence import narrative_record

    cards = CardStore(root, "alice")
    instant = utc_now() - timedelta(seconds=2)

    def captured(session, seq, body):
        cards.ensure_session("web", session)
        with patch("run.cards.store.utc_now", return_value=instant.isoformat()):
            card = cards.append("web", session, "i-" + session, "user_text", {"text": body}, level="initial")
        assert card.seq == seq
        with cards.db() as db:
            state = db.execute("SELECT * FROM card_sessions WHERE session_id=?", (session,)).fetchone()
            return capture_history_sources(db, state, [narrative_record(card)], [{"evidence_rounds": [seq]}])

    older = captured("s", 1, "甲")
    current = captured("s", 2, "乙")
    later = captured("s", 3, "丙")
    assert evidence(root, 2, instant, "乙", batch=current)["created"]
    assert evidence(root, 1, instant, "甲", batch=older)["rejected"] == 1
    for seq in range(1, 4):
        captured("other", seq, "占位")
    other = captured("other", 4, "其他")
    assert evidence(root, 4, instant, "其他", batch=other)["rejected"] == 1
    different = replace(later, identity=("web", "s", "another-generation"))
    assert evidence(root, 3, instant, "丙", batch=different)["rejected"] == 1
    assert evidence(root, 3, instant, "丙", batch=later)["updated"]
    with connection(root, "alice") as db:
        assert db.execute("SELECT evidence_order FROM memory_fragments").fetchone()[0].endswith(":3")
    assert query_memory(root, "alice")["matches"][0]["snippet"] == "丙"
    manual = utc_now() - timedelta(seconds=1)
    MemoryStore(root, "alice", {}).edit_fragment("seven_days", "地点", "手动修订", now=manual)
    tied = replace(captured("s", 4, "丁"), recorded={4: manual.isoformat()})
    assert evidence(root, 4, manual, "丁", batch=tied)["rejected"] == 1
    assert query_memory(root, "alice")["matches"][0]["snippet"] == "手动修订"


def test_date_only_order_allows_new_day_not_intra_day(root):
    now = utc_now()
    assert evidence(root, 1, now - timedelta(days=1), "甲")["created"]
    assert evidence(root, 2, now, "乙", precise=False)["updated"]
    assert evidence(root, 3, now, "丙")["rejected"] == 1
    assert query_memory(root, "alice")["matches"][0]["snippet"] == "乙"


def test_structured_edit_and_forget_use_their_own_read_versions(root):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "偏好", "原文")
    ctx = {"root": str(root), "user": "alice", "memory_intent_current": True,
           "memory_snapshots": {"seven_days:偏好.md": ["f1", 1]}}
    assert manage("edit", tier="seven_days", filename="偏好", content="更新", memory_type="A", context=ctx)["ok"]
    with pytest.raises(PermissionError, match="已变化"):
        manage("forget", tier="seven_days", filename="偏好", context=ctx)
    ctx["memory_snapshots"] = {"seven_days:偏好.md": ["f1", 2]}
    assert manage("forget", tier="seven_days", filename="偏好", context=ctx)["forgotten"]
    assert not query_memory(root, "alice")["matches"]


def test_failed_native_checkpoint_never_publishes_a_batch(tmp_path):
    from tests.cards.test_native_replay_migration import setup_native, response as batch_response

    cards, integration = setup_native(tmp_path)
    native = NativeFidelity(integration.id)
    snap = RequestSnapshot(cards.snapshot("web", "native"), "fixed", DynamicTail(), "[]")
    integration.request_started()
    with patch("run.conversation.native_fidelity.append_native_batch", side_effect=RuntimeError("disk full")):
        with pytest.raises(RuntimeError, match="disk full"):
            native.accept_and_checkpoint(integration, batch_response(), snapshot=snap, continuation_required=True)
    assert native.fixed is None and native.last_tail is None and not native.sent_tails
    assert not native.batches and not native.calls and not native.native_ids and native.replay_bytes == 0
    native.accept_and_checkpoint(integration, batch_response(), snapshot=snap, continuation_required=True)
    assert NativeFidelity.restore(integration).batches == native.batches


@pytest.mark.parametrize("prompt,guide,body,allowed", [
    (TEMP, GUIDE, "长期使用方案 B", False),
    (QUESTION, GUIDE, "每句带表情", False),
    (QUESTION, "请记住我喜欢 C", "我喜欢 C", True),
    (QUESTION, "请记住我喜欢 C", "我喜欢 B", False),
])
def test_raw_guidance_inherits_context_even_across_claims(root, prompt, guide, body, allowed):
    from run.memory.sources import capture_history_sources
    from run.memory.evidence import narrative_record
    from tests.type_assertions import require_present

    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s")
    initial = cards.append("web", "s", "i", "user_text", {"text": prompt}, level="initial")
    follow = cards.append("web", "s", "i", "user_text", {"text": guide}, level="guidance")
    evidence_rows = [dict(require_present(narrative_record(initial)), context_only=True), narrative_record(follow)]
    candidate = dict(action="create", filename="约定", content=body, evidence_rounds=[follow.seq])
    with cards.db() as db:
        state = db.execute("SELECT * FROM card_sessions WHERE session_id='s'").fetchone()
        batch = capture_history_sources(db, state, evidence_rows, [candidate])
    result = MemoryStore(root, "alice", {}).upsert_candidates([candidate], history_sources=batch)
    assert result["rejected"] == int(not allowed)
    assert bool(result["created"]) == allowed


def test_accepted_native_history_rebuilds_only_with_current_invalid_set(tmp_path, monkeypatch):
    cfg = workspace(tmp_path, "deepseek-flash", stream=False)
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg["todo"] = {"enabled": False}
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    sent = []
    invalid = ["M1"]
    monkeypatch.setattr("run.conversation.main_orchestration.read_dynamic_tail",
                        lambda *a, **kw: {"memory_version": 7, "invalid_memory": invalid.copy()})

    def endpoint(request, **_):
        wire = request.data.decode()
        sent.append(wire)
        if "CardStream context compaction" in wire:
            return native_response({"content": "## Completed & Key Decisions\nEcho verified. Do not repeat."}, stream=False)
        if len(sent) == 1:
            return native_response({"reasoning_content": "PRIVATE_A", "tool_calls": [{
                "index": 0, "id": "call_A", "type": "function",
                "function": {"name": "echo", "arguments": json.dumps({"value": "A " * 700})},
            }]}, stream=False, tool=True)
        return native_response({"content": "OK"}, stream=False)

    events = []
    with patch("urllib.request.urlopen", side_effect=endpoint):
        for event in iter_request_events({"user": "alice", "source": "web", "session_id": "invalid",
                                          "prompt": "echo once"}, root=tmp_path):
            events.append(event)
            if event.type == "tool_call_result":
                invalid[:] = ["M2"]
    assert events[-1].type == "done", events[-1].error
    raw = CardStore(tmp_path, "alice").raw_page("web", "invalid")
    call_card, = [c for c in raw if c.raw_kind == "tool_call"]
    terminal, = [c for c in raw if c.raw_kind == "tool_result" and not c.raw_payload["execution"]["execution_live"]]
    assert call_card.tool_call_id == terminal.tool_call_id and terminal.raw_payload["execution"]["status"] == "completed"
    assert len(sent) == 3 and "M1" in sent[0] and "M2" in sent[-1]
    assert "M1" not in sent[-1] and "PRIVATE_A" not in sent[-1]
