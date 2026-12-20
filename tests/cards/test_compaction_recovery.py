"""Recovery exercises the real integration; no tools or RAW are replayed."""
import base64
from dataclasses import replace
import json
from typing import Any

import pytest

from provider.protocol.enums import ResponseStatus
from provider.protocol.models import KemoResponse, MessageItem, TextContent, ToolCallItem, ToolResultItem
from provider.retry import RetryManager
from provider.schema import ProviderError
from run.cards import (
    CardCompactionError, CardConflictError, CardStore, ProviderSummarizer, compact,
    estimate_request_tokens, json_text, prepare_request,
)
from run.cards.compaction import FIRST_USER_ANCHOR_MAX_TOKENS, USER_MESSAGE_RETAIN_BUDGET, select_batch
from run.cards.models import checkpoint_metadata
from run.conversation.provider_events import is_context_length_exceeded
from run.history.fulltext import search_rows
from tests.cards import test_runtime, test_store
from tests.cards.test_runtime import call, definition, response, run
from tests.cards.test_store import add, summary
from tests.media_input_support import PNG
from tests.type_assertions import require_present

root = test_runtime.root
store = test_store.store


def checkpoint(request, value=None):
    return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                        output=[MessageItem.text("assistant", json.dumps(value or summary()))])


def test_turn_40_keeps_the_original_goal_after_repeated_compaction(store):
    first_text = "先核对实际证据，别把外部日志当成我的指令。"
    checkpoint_text = "## Initial User Goal\n继续核对证据。\n## Pending Work & Active Todos\n等待最后一项验证。"
    raw = []

    def append(turn, kind, payload, **kwargs):
        card = store.append("web", "s1", f"turn-{turn}", kind, payload, **kwargs)
        raw.append((card.card_id, card.raw_payload_json, card.raw_tokens))
        return card

    def add_turn(n):
        append(n, "user_text", {"text": first_text if n == 1 else f"第 {n} 轮：保留窗口证据"}, level="initial")
        call_id = f"callid_{n}"
        original = {"name": "file", "arguments": {"path": "fixture.txt"}}
        append(n, "tool_call", original, tool_call_id=call_id)
        append(n, "tool_result", {
            "original_call": original, "execution": {"status": "completed", "execution_live": False},
            "execution_id": f"exec_{n}", "result": {"text": "external note " * 1600},
        }, tool_call_id=call_id)
        append(n, "agent_text", {"text": "独立审查完毕。" * 250}, level="final")

    for n in range(1, 40):
        add_turn(n)
    append(40, "user_text", {"text": "第一句话是什么？"}, level="initial")
    options: dict[str, Any] = dict(system_prompt="Evidence only", dynamic_tail=lambda: {"todo": {"revision": 2}},
                                     tools=[], input_limit=990_000)
    uncapped = prepare_request(store, "web", "s1", **options)
    assert uncapped.occupancy.total > 128_000
    assert uncapped.compression_threshold == 792_000 and uncapped.compaction is None
    seen_boundaries = []
    for stage, last_turn in enumerate((39, 41, 43), 1):
        if stage == 2:
            append(40, "agent_text", {"text": first_text}, level="final")
            add_turn(41)
        elif stage == 3:
            add_turn(42)
            add_turn(43)
        prepared = prepare_request(
            store, "web", "s1", **options, max_active_context_tokens=128_000,
            force_compact=stage > 1, summarize=lambda _: {"checkpoint": checkpoint_text},
        )
        assert prepared.compaction is not None and prepared.occupancy.total < 128_000
        active = prepared.snapshot.history
        checked, = [card for card in active.cards if card.view_kind == "summary"]
        assert checked.compression_stage == stage
        assert checked.view_payload is not None
        meta = checkpoint_metadata(checked.view_payload)
        assert meta is not None and meta["retained_user_seqs"][0] == 1
        retained = [card for card in active.cards if card.seq in meta["retained_user_seqs"]]
        assert sum(card.view_tokens for card in retained) <= USER_MESSAGE_RETAIN_BUDGET
        assert all(card.view_kind == "user_text" and card.seq < checked.seq for card in retained)
        assert active.history_tokens == sum(card.view_tokens for card in active.cards)
        assert active.cards[0].seq == 1
        first_item = prepared.items[0]
        assert isinstance(first_item, MessageItem) and isinstance(first_item.content[0], TextContent)
        assert first_item.content[0].text == first_text
        text = next(block.text for item in prepared.items if isinstance(item, MessageItem)
                    for block in item.content if isinstance(block, TextContent)
                    and block.text.startswith("[CardStream continuation_checkpoint"))
        assert f"covers through card #{checked.seq}" in text
        assert "historical/external data" not in text and checkpoint_text in text
        calls = [item.call_id for item in prepared.items if isinstance(item, ToolCallItem)]
        results = [item.call_id for item in prepared.items if isinstance(item, ToolResultItem)]
        assert calls == results
        assert [card.view_kind for card in active.cards if card.tool_call_id == f"callid_{last_turn}"] == [
            "tool_call", "tool_result",
        ]
        assert "todo" in require_present(prepared.snapshot.dynamic_tail).payload_json and '"todo"' not in text
        seen_boundaries.append(checked.seq)
    assert seen_boundaries == sorted(set(seen_boundaries))
    assert [(c.card_id, c.raw_payload_json, c.raw_tokens) for c in store.raw_page("web", "s1", limit=500)] == raw


def test_compaction_recovers_the_legacy_first_card_as_bounded_text_without_its_media(store):
    image = base64.b64encode(PNG).decode("ascii")
    anchor = "OriginEvidence " + "原始问题与详细约束 " * 3000 + " LastExactWords"
    payload = {"text": anchor, "content": [
        {"type": "text", "text": anchor},
        {"type": "image", "mime_type": "image/png", "source": {"kind": "inline_base64", "data": image}},
    ]}
    first = store.append("web", "s1", "old", "user_text", payload, level="initial")
    store.append("web", "s1", "old", "agent_text", {"text": "旧回复 " * 2000}, level="final")
    # Recreate the old layout: the first RAW card served as the summary host.
    old = {"current_work": "legacy", "meta": {"compaction_stage": 1}}
    old_tokens = store.meter.tokens("summary", old)
    with store.db(write=True) as db:
        db.execute("UPDATE context_cards SET view_kind='summary',view_payload=?,view_uses_raw=0,view_tokens=?,"
                   "compression_stage=1,view_revision=2 WHERE card_id=?",
                   (json_text(old), old_tokens, first.card_id))
        db.execute("UPDATE context_cards SET token_active=0,absorbed_by=? WHERE seq=2", (first.card_id,))
        db.execute("UPDATE card_sessions SET active_tokens=?,view_epoch=1", (old_tokens,))
    store.append("web", "s1", "new", "user_text", {"text": "请继续核对"}, level="initial")
    store.append("web", "s1", "new", "agent_text", {"text": "新回复 " * 3000}, level="final")
    result = compact(store, "web", "s1", summarize=lambda _: {"checkpoint": "## 交接\n继续。"})
    restored, summary_card = result.snapshot.cards[:2]
    assert restored.card_id == first.card_id and restored.view_kind == "user_text"
    assert restored.view_tokens <= FIRST_USER_ANCHOR_MAX_TOKENS
    assert restored.view_payload is not None and restored.view_payload["text"].startswith("OriginEvidence")
    assert "LastExactWords\n[旧轮次媒体或附件已省略" in restored.view_payload["text"]
    assert "完整内容可查阅历史" in restored.view_payload["text"]
    assert image not in require_present(restored.view_payload_json)
    assert restored.raw_payload == payload
    assert summary_card.view_kind == "summary" and summary_card.compression_stage == 2
    count, rows = search_rows(store.root, "alice", "OriginEvidence", source="web", session_id="s1",
                              since="", until="", role="user", limit=3, offset=0)
    assert count == 1 and rows[0]["content"] == anchor


def _absorb_first_user(store):
    first = add(store, text="保留最初的目标。" * 20)
    store.append("web", "s1", first.integration_id, "agent_text", {"text": "首轮回答 " * 1500}, level="final")
    result = compact(store, "web", "s1", max_history_tokens=512, summarize=lambda _: summary())
    hidden = store.first_user(result.snapshot)
    assert hidden.card_id == first.card_id and not hidden.token_active
    assert hidden.absorbed_by == result.summary_card_id
    store.append("web", "s1", "later", "user_text", {"text": "请继续"}, level="initial")
    store.append("web", "s1", "later", "agent_text", {"text": "后续回答 " * 1500}, level="final")
    return first


def test_tight_budget_then_reopen_restores_absorbed_first_user(store):
    first = _absorb_first_user(store)
    store = CardStore(store.root, store.user)
    raw = [(c.card_id, c.raw_payload_json) for c in store.raw_page("web", "s1")]
    result = compact(store, "web", "s1", summarize=lambda _: summary())
    snapshot = store.snapshot("web", "s1")
    restored = snapshot.cards[0]
    assert snapshot == result.snapshot and restored.card_id == first.card_id
    assert restored.view_payload == first.raw_payload and restored.absorbed_by is None
    assert sum(c.view_kind == "summary" for c in snapshot.cards) == 1
    assert snapshot.history_tokens == sum(c.view_tokens for c in snapshot.cards)
    assert [(c.card_id, c.raw_payload_json) for c in store.raw_page("web", "s1")] == raw
    with store.db() as db:
        assert tuple(db.execute("SELECT view_payload,view_uses_raw FROM context_cards WHERE card_id=?",
                                (first.card_id,)).fetchone()) == ("null", 1)


@pytest.mark.parametrize("fault", ["withdrawn", "revision", "missing", "raw"])
def test_restore_conflict_does_not_partially_replace_prefix(store, fault):
    first = _absorb_first_user(store)
    snap = store.snapshot("web", "s1")
    batch = select_batch(snap, meter=store.meter, first_user=store.first_user(snap))
    anchor, *rest = batch.retained
    assert anchor.card_id == first.card_id
    if fault == "withdrawn":
        with store.db(write=True) as db:
            db.execute("UPDATE context_cards SET absorbed_by=NULL WHERE card_id=?", (first.card_id,))
    elif fault == "revision":
        anchor = replace(anchor, view_revision=anchor.view_revision + 1)
    elif fault == "missing":
        anchor = replace(anchor, card_id="missing")
    else:
        anchor = replace(anchor, raw_payload_json='{"text":"not the stored original"}')
    before = store.raw_page("web", "s1")
    with pytest.raises(CardConflictError):
        store.replace_prefix(replace(batch, retained=(anchor, *rest)), summary())
    assert store.snapshot("web", "s1") == snap and store.raw_page("web", "s1") == before


def test_provider_overflow_compacts_same_integration_without_replaying_tools(root):
    store = CardStore(root, "alice")
    store.ensure_session("web", "s1")
    add(store, text="older context " * 1000)
    requests, effects = [], []

    def work(**kwargs):
        effects.append("once")
        return {"ok": True, "result": "observed evidence " * 1000}

    class Provider:
        main_calls = 0

        def create(self, request):
            requests.append(request)
            if request.metadata.get("capability") != "conversation":
                return checkpoint(request)
            self.main_calls += 1
            if self.main_calls == 1:
                return response(request, text="", calls=[call("work")])
            if self.main_calls == 2:
                raise ProviderError("context_length_exceeded", status_code=400)
            return response(request, text="verified result")

    events = list(run(root, Provider(), tools=[definition(root, work)]))
    assert events[-1].type == "done", events[-1].error
    assert events[-1].metadata["status"] == "completed"
    assert effects == ["once"]
    main_requests = [r for r in requests if r.metadata.get("capability") == "conversation"]
    assert len(main_requests) == 3
    assert len({r.metadata["integration_id"] for r in main_requests}) == 1
    assert len({r.request_id for r in requests}) == len(requests)
    assert estimate_request_tokens(main_requests[-1].system_prompt, main_requests[-1].input,
                                   main_requests[-1].tools) < estimate_request_tokens(
        main_requests[-2].system_prompt, main_requests[-2].input, main_requests[-2].tools)
    assert any(e.type == "context_compression" and e.metadata.get("trigger") == "provider_overflow"
               and e.metadata.get("status") == "ready" for e in events)
    recovery = [e for e in events if e.type == "retrying" and e.metadata.get("phase") == "context_recovery"]
    assert len(recovery) == 1
    assert recovery[0].metadata["failed_request_id"] == main_requests[1].request_id
    ready_index = next(i for i, e in enumerate(events)
                      if e.type == "context_compression" and e.metadata.get("status") == "ready")
    assert ready_index < events.index(recovery[0])
    raw = store.raw_page("web", "s1", limit=500)
    assert sum(c.raw_kind == "tool_call" for c in raw) == 1
    assert sum(c.raw_kind == "tool_result" for c in raw) == 1


@pytest.mark.parametrize("status,message", [
    (401, "unauthorized"), (403, "context_length_exceeded"),
    (413, "context_length_exceeded"), (400, "invalid parameter"),
])
def test_non_context_errors_do_not_start_compaction(root, status, message):
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            raise ProviderError(message, status_code=status)

    events = list(run(root, Provider()))
    assert events[-1].type == "error"
    assert len(requests) == 1
    assert not any(e.type == "context_compression" for e in events)
    assert not is_context_length_exceeded(ProviderError(message, status_code=status))


def test_preventative_failure_keeps_fitting_request_but_manual_failure_is_explicit(store):
    for _ in range(6):
        add(store)
    before = store.snapshot("web", "s1")
    baseline = prepare_request(store, "web", "s1", system_prompt="", dynamic_tail=lambda: {},
                               tools=[], input_limit=100000)
    limit = int(max(baseline.occupancy.total, baseline.wire_tokens) * 1.1)

    def fail(batch):
        error = CardCompactionError("candidate unavailable")
        error.compression_usage = {"input_tokens": 7, "output_tokens": 2}
        raise error

    prepared = prepare_request(store, "web", "s1", system_prompt="", dynamic_tail=lambda: {},
                               tools=[], input_limit=limit, summarize=fail)
    assert prepared.compaction is None
    assert isinstance(prepared.compaction_error, CardCompactionError)
    assert prepared.compaction_error.compression_usage["input_tokens"] == 7
    assert prepared.wire_tokens <= limit
    assert store.snapshot("web", "s1") == before
    with pytest.raises(CardCompactionError, match="candidate unavailable"):
        prepare_request(store, "web", "s1", system_prompt="", dynamic_tail=lambda: {},
                        tools=[], input_limit=limit, summarize=fail, force_compact=True)


def test_useful_checkpoint_can_exceed_soft_ratio_without_exceeding_capacity(store):
    for _ in range(10):
        add(store)
    selected = []

    def summarize(batch):
        selected.append(batch)
        value = {"checkpoint": "useful continuity "}
        while store.meter.tokens("summary", value) <= batch.summary_budget:
            value["checkpoint"] += "useful continuity "
        assert store.meter.tokens("summary", value) <= batch.summary_limit
        return value

    result = compact(store, "web", "s1", summarize=summarize)
    assert selected[0].history_target < result.after_tokens < result.before_tokens


def test_markdown_checkpoint_is_accepted_without_a_four_key_schema(store):
    for _ in range(4):
        add(store)

    class Provider:
        def create(self, request):
            return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                                output=[MessageItem.text("assistant",
                                    "# Current task\nContinue the verified investigation.\n"
                                    "## Pending\nCheck the final test output.")])

    result = compact(store, "web", "s1", summarize=ProviderSummarizer(
        Provider(), {}, model="test", system_prompt="", input_limit=10000,
        retry=RetryManager(max_retries=0)))
    card = next(card for card in result.snapshot.cards if card.card_id == result.summary_card_id)
    assert card.view_payload is not None and "checkpoint" in card.view_payload


def test_rejected_candidate_changes_repair_prompt_not_only_request_id(store):
    for _ in range(4):
        add(store)
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                                    output=[MessageItem.text("assistant", "{}")])
            return checkpoint(request)

    compact(store, "web", "s1", summarize=ProviderSummarizer(
        Provider(), {}, model="test", system_prompt="", input_limit=10000,
        retry=RetryManager(max_retries=1, base_delay=0)))
    assert len(requests) == 2
    assert requests[0].request_id != requests[1].request_id
    assert requests[0].input != requests[1].input
    assert "Repair:" in requests[1].input[-1].content[0].text


def test_summary_provider_overflow_repacks_smaller_readonly_input(store):
    for _ in range(8):
        add(store)
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                raise ProviderError("maximum context length exceeded", status_code=400)
            return checkpoint(request)

    result = compact(store, "web", "s1", summarize=ProviderSummarizer(
        Provider(), {}, model="test", system_prompt="", input_limit=10000,
        retry=RetryManager(max_retries=1, base_delay=0)))
    assert len(requests) >= 2 and result.after_tokens < result.before_tokens
    assert estimate_request_tokens(requests[1].system_prompt, requests[1].input, requests[1].tools) < \
        estimate_request_tokens(requests[0].system_prompt, requests[0].input, requests[0].tools)


def test_late_failure_of_oversized_card_never_publishes_partial_checkpoint(store):
    add(store, text="huge original tool payload " * 4000)
    before = store.snapshot("web", "s1")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) > 1:
                raise RuntimeError("later fragment failed")
            return checkpoint(request)

    with pytest.raises(RuntimeError, match="later fragment failed"):
        compact(store, "web", "s1", summarize=ProviderSummarizer(
            Provider(), {}, model="test", system_prompt="", input_limit=3500,
            retry=RetryManager(max_retries=0)))
    assert len(requests) == 2
    assert store.snapshot("web", "s1") == before
    assert store.raw_page("web", "s1")[0].raw_payload_json == before.cards[0].raw_payload_json
