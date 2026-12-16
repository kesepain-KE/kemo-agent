"""Auto thresholds exercise the real request, session storage and status paths."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from http.client import IncompleteRead
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from provider.protocol.enums import IncompleteReason, ResponseStatus
from provider.protocol.models import IncompleteDetails, KemoResponse, ModelCapabilities, Usage, text_from_content
from run.cards import CardStore, prepare_request
from run.context.decision import decide_threshold
from run.context.policy import ContextPolicy
from run.context.service import context_status
from run.conversation import GuidanceMailbox
from run.infra.usage import new_usage_total
from tests.cards.test_compaction_recovery import checkpoint
from tests.cards.test_runtime import response, root, run, run_clock
from tests.cards.test_store import add, store, summary
from tests.cards.test_user_decisions import execute, stored_question
from tests.type_assertions import require_present
from web.app import create_app
from web.errors import InvalidRequestError
from web.service import WebRunService


def enable_auto(root, **settings):
    path = root / "config/global_config.yaml"
    config = json.loads(path.read_text("utf-8"))
    config["agents"].update(context_compression_mode="auto", max_active_context_tokens=2500, **settings)
    path.write_text(json.dumps(config), "utf-8")


class AutoProvider:
    input_limit = 600_000

    def capabilities(self, model, **kwargs):
        return ModelCapabilities.model_validate({
            "protocol_version": "2.0", "model": model, "provider_id": "fake",
            "provider_model": model, "input_modalities": ["text"],
            "limits": {"max_input_tokens": self.input_limit},
        })


def test_idle_and_new_run_inherit_only_this_sessions_auto_decision(root, monkeypatch):
    enable_auto(root)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    add(cards, text="old context " * 1600)
    decisions = []

    class Provider(AutoProvider):
        def create(self, request):
            if request.metadata.get("purpose") == "context_window_decision":
                decisions.append(request)
                return response(request, '{"threshold_tokens":512000,"reason":"保留证据"}' if len(decisions) == 1 else "bad")
            if request.metadata.get("capability") != "conversation":
                return checkpoint(request)
            return response(request, "verified result")

    def send(**options):
        events = list(run(root, Provider(), **options))
        assert events[-1].metadata["status"] == "completed", events[-1].error
        return next(e.metadata["context_snapshot"] for e in events if e.type == "context_window")

    first = send(compress=True)
    assert first["compression_threshold"] == 512_000
    # A fresh interpreter cannot reuse live policy objects or capability caches.
    cold = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", """
import json, sys
from pathlib import Path
from run.context.service import context_status
info = {"user": "alice", "source": "web", "session_id": "s1"}
window = context_status(info, root=Path(sys.argv[1]))["context"]
print(json.dumps([window["compression_threshold"], window["context_policy"]["scope"]]))
""", str(root)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert cold.returncode == 0, cold.stderr
    assert json.loads(cold.stdout) == [512_000, "session"]
    old = cards.snapshot("web", "s1")
    monkeypatch.setattr("run.extensions.model_capabilities._capability_cache", {})
    with TestClient(create_app(root=root), base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for endpoint in ("overview", "runtime/status"):
            reply = client.get(f"/api/users/alice/{endpoint}", params={"session_id": "s1", "sections": "summary"})
            assert reply.status_code == 200, reply.text
            data = reply.json()
            window = data["context_snapshot"] if endpoint == "overview" else data["context"]["context_snapshot"]
            assert window["compression_threshold"] == 512_000
            assert window["context_policy"] == {"mode": "auto", "scope": "session",
                                                "decision_status": "applied", "decision_reason": "保留证据"}
    assert cards.snapshot("web", "s1").fingerprint == old.fingerprint
    assert send(session_id="s2")["compression_threshold"] == 384_000
    from run.history.registry_store import mutate_registry_record
    renamed = mutate_registry_record(root, "alice", "web", "s1", lambda row: {**row, "title": "新标题"})
    assert renamed and "auto_context" not in renamed
    second = send()
    assert second["compression_threshold"] == 512_000
    assert second["context_policy"]["run_id"] != first["context_policy"]["run_id"]
    assert second["view_epoch"] == old.view_epoch and len(decisions) == 1
    assert not cards.save_auto_context(old, {"threshold": 222_000})
    assert send(compress=True)["context_policy"]["decision_status"] == "fallback"
    assert send()["context_policy"]["decision_status"] == "applied"
    monkeypatch.setattr("run.extensions.model_capabilities._capability_cache", {})
    monkeypatch.setattr(Provider, "input_limit", 450_000)
    assert send()["compression_threshold"] == 434_000
    user_file = root / "users/alice/user_config.yaml"
    config = json.loads(user_file.read_text("utf-8"))
    config["provider"]["model"] = "other"
    user_file.write_text(json.dumps(config), "utf-8")
    assert send()["compression_threshold"] == 384_000


def test_auto_deferral_survives_idle_and_rearms_after_space_returns(root, monkeypatch):
    enable_auto(root)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    for _ in range(8):
        add(cards, text=" history" * 300)
    tail = {"state": " state" * 14_200}
    monkeypatch.setattr("run.conversation.main_orchestration.read_dynamic_tail", lambda *args, **kwargs: dict(tail))

    class Provider(AutoProvider):
        input_limit = 16_000

        def create(self, request):
            assert request.metadata.get("purpose") != "context_window_decision"
            return response(request) if request.metadata.get("capability") == "conversation" else checkpoint(request)

    def send(**options):
        events = list(run(root, Provider(), **options))
        assert events[-1].metadata["status"] == "completed", events[-1].error
        with cards.db() as db:
            records = [json.loads(row[0]) for row in db.execute("SELECT record_json FROM card_integrations ORDER BY rowid")]
        return records[-1]

    first = send(compress=True)
    assert first["context_window"]["compression_threshold"] is None
    info = {"user": "alice", "source": "web", "session_id": "s1"}
    idle = context_status(info, root=root)["context"]
    assert idle["context_policy"]["scope"] == "session" and idle["compression_threshold"] is None
    second = send()
    assert second["context_recheck"] == first["context_recheck"]
    tail.clear()
    assert send()["context_window"]["compression_threshold"] == 15_000
    assert context_status(info, root=root)["context"]["context_policy"]["decision_status"] == "rearmed"


def test_auto_threshold_applies_in_the_same_run_and_refresh_uses_it(root, run_clock):
    enable_auto(root, output_reserve=10_000)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    for _ in range(11):
        add(cards, text=" context" * 400)
    original = {card.card_id: card.raw_payload_json for card in cards.raw_page("web", "s1")}
    seed = prepare_request(cards, "web", "s1", system_prompt="", dynamic_tail=dict, tools=[],
                           input_limit=600_000)
    # Route-level calibration exercises real 384K/512K/600K boundaries
    # with small fixture bodies. It must never shrink on low usage reports.
    from run.cards import CardMeter
    cards.meter = CardMeter.for_model("kemo", "fake")
    cards.observe_usage(seed.snapshot, request_id="calibration", estimated=10, actual=1000)
    mailbox = GuidanceMailbox()
    observations, windows, order = [], [], []
    service = WebRunService(root)
    client = TestClient(create_app(root=root, service=service), base_url="http://localhost", client=("127.0.0.1", 50000))

    class Provider(AutoProvider):
        def create(self, request):
            if request.metadata.get("purpose") == "context_window_decision":
                assert not request.tools and request.tool_choice.mode == "none"
                assert request.generation.max_output_tokens == 8192
                assert cards.snapshot("web", "s1").view_epoch == 1
                observations.append(json.loads(text_from_content(request.input[0].content)))
                order.append("decision")
                return response(request, '{"threshold_tokens":512000,"reason":"跨模块依赖仍有效"}')
            if request.metadata.get("capability") != "conversation":
                order.append("summary")
                return checkpoint(request)
            order.append("main")
            if len(windows) == 1:
                # Next request is about 498K including the already compacted
                # context, above both 384K and 80% but below the live threshold.
                length = (498_000 - windows[0]["wire_tokens"]) // 100
                assert length > 0
                mailbox.offer(" next" * length)
                run_clock.now += 61
            return response(request, "verified result")

    events = []
    for event in run(root, Provider(), _guidance_queue=mailbox):
        events.append(event)
        if event.type != "context_window":
            continue
        snapshot = event.metadata["context_snapshot"]
        windows.append(snapshot)
        path = "overview" if len(windows) == 1 else "runtime/status"
        reply = client.get(f"/api/users/alice/{path}", params={"session_id": "s1", "sections": "summary"})
        assert reply.status_code == 200, reply.text
        readback = reply.json()
        if len(windows) == 1:
            assert readback["context_snapshot"]["compression_threshold"] == snapshot["compression_threshold"]
            assert readback["context_snapshot"]["context_policy"] == snapshot["context_policy"]
            service.patch_global_config({"agents": {"context_compression_mode": "fixed_ratio"}})
        else:
            assert readback["context"]["compression_threshold"] == snapshot["compression_threshold"]

    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].error
    assert order[-3:] == ["decision", "main", "main"] and set(order[:-3]) == {"summary"}
    assert len(observations) == 1 and len(windows) == 2
    assert observations[0]["next_input_tokens_estimate"] == max(windows[0]["total_tokens"], windows[0]["wire_tokens"])
    assert observations[0]["input_limit_tokens"] == 600_000
    assert all(window["compression_threshold"] == 512_000 for window in windows)
    assert windows[0]["context_policy"]["decision_status"] == "applied"
    assert len({window["context_policy"]["run_id"] for window in windows}) == 1
    assert 480_000 < windows[1]["wire_tokens"] < 512_000
    assert windows[1]["view_epoch"] == windows[0]["view_epoch"] == 1
    assert require_present(events[-1].usage)["provider_request_count"] == len(order)
    assert all(card.raw_payload_json == original[card.card_id]
               for card in cards.raw_page("web", "s1") if card.card_id in original)
    readback = context_status({"user": "alice", "source": "web", "session_id": "s1"}, root=root)
    assert readback["context"]["context_policy"] == {"mode": "fixed_ratio", "scope": "default"}
    assert readback["context"]["compression_threshold"] == 480_000


@pytest.mark.parametrize(("output_reserve", "model_limit", "expected"), [
    (1000, None, 1000), (10_000, 512, 512),
])
def test_auto_decision_output_budget_honors_host_and_model_limits(output_reserve, model_limit, expected):
    capabilities = AutoProvider().capabilities("fake")
    capabilities.limits.max_output_tokens = model_limit

    class Provider:
        def create(self, request):
            assert request.generation.max_output_tokens == expected
            return response(request, '{"threshold_tokens":512000,"reason":"保留证据"}')

    assert decide_threshold(
        {"input_limit_tokens": 600_000}, provider=Provider(), config={}, model="fake",
        capabilities=capabilities, capacity={"configured_token_limit": 600_000, "output_reserve": output_reserve},
        cancel_event=threading.Event(), remaining_seconds=15.0, usage_total=new_usage_total(),
    ) == (512_000, "applied", "保留证据")


@pytest.mark.parametrize("reject_summary", [False, True])
def test_auto_rechecks_before_hard_capacity_and_rearms_in_the_same_run(root, run_clock, monkeypatch, reject_summary):
    enable_auto(root)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    for _ in range(8):
        add(cards, text=" history" * 300)
    original = cards.raw_page("web", "s1")
    mailbox = GuidanceMailbox()
    windows, rechecks = [], []
    tail = {"state": " state" * 14_200}
    monkeypatch.setattr("run.conversation.main_orchestration.read_dynamic_tail", lambda *args, **kwargs: dict(tail))
    client = TestClient(create_app(root=root), base_url="http://localhost", client=("127.0.0.1", 50000))

    class Provider(AutoProvider):
        input_limit = 16_000

        def create(self, request):
            assert request.metadata.get("purpose") != "context_window_decision"
            if request.metadata.get("capability") != "conversation":
                if reject_summary and len(windows) == 2:
                    return response(request, '{"checkpoint":')
                return checkpoint(request)
            window = windows[-1]
            if len(windows) == 1:
                room = window["input_limit_tokens"] - max(window["wire_tokens"], window["total_tokens"])
                assert room > 250
                mailbox.offer(" new" * (room * 5 // 8))
            elif len(windows) == 2:
                run_clock.now += 61
                mailbox.offer("核对新证据")
            elif len(windows) == 3:
                tail.clear()
                mailbox.offer("收尾")
            return response(request, "verified result")

    events = []
    for event in run(root, Provider(), compress=True, _guidance_queue=mailbox):
        events.append(event)
        if event.type == "context_window":
            window = event.metadata["context_snapshot"]
            windows.append(window)
            reply = client.get("/api/users/alice/runtime/status", params={"session_id": "s1"})
            assert reply.status_code == 200, reply.text
            readback = reply.json()["context"]["context_snapshot"]
            assert readback["context_policy"] == window["context_policy"]
            assert readback["compression_threshold"] == window["compression_threshold"]
            assert "context_recheck" not in readback and "context_recheck" not in window
            with cards.db() as db:
                record = json.loads(db.execute("SELECT record_json FROM card_integrations").fetchone()[0])
            rechecks.append(record.get("context_recheck"))

    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()
    first, cooldown, rechecked, recovered = windows
    first_used = max(first["wire_tokens"], first["total_tokens"])
    cooldown_used = max(cooldown["wire_tokens"], cooldown["total_tokens"])
    assert (first_used + 16_000) // 2 <= cooldown_used < 16_000
    assert [window["context_policy"]["decision_status"] for window in windows] == [
        "no_room", "no_room", "no_room", "rearmed",
    ]
    assert [window["compression_threshold"] for window in windows] == [None, None, None, 15_000]
    epoch = 1 if reject_summary else 2
    assert [window["view_epoch"] for window in windows] == [1, 1, epoch, epoch]
    assert len({window["context_policy"]["run_id"] for window in windows}) == 1
    assert [(event.metadata["trigger"], event.metadata["status"]) for event in events
            if event.type == "context_compression" and event.metadata["status"] != "started"] == [
        ("manual", "ready"), ("occupancy", "failed" if reject_summary else "ready"),
    ]
    rechecked_used = max(rechecked["wire_tokens"], rechecked["total_tokens"])
    assert rechecks == [
        [(first_used + 16_000) // 2, first["last_seq"]],
        [(first_used + 16_000) // 2, first["last_seq"]],
        [(rechecked_used + 16_000) // 2, rechecked["last_seq"]],
        None,
    ]
    assert [(card.card_id, card.raw_payload_json) for card in cards.raw_page("web", "s1")[:len(original)]] == [
        (card.card_id, card.raw_payload_json) for card in original
    ]


@pytest.mark.parametrize("poll_result", ["completed", "foreign", "disconnected"])
def test_running_decision_polls_original_response_without_counting_another_inference(root, poll_result):
    enable_auto(root)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    add(cards, text="old context " * 1600)
    requests, decisions, queries = [], [], []

    class Provider(AutoProvider):
        def create(self, request):
            requests.append(request)
            if request.metadata.get("purpose") == "context_window_decision":
                decisions.append(request)
                return KemoResponse(
                    id="resp_window_decision_running", request_id=request.request_id, model=request.model,
                    status=ResponseStatus.INCOMPLETE, incomplete_details=IncompleteDetails.model_validate({"reason": "running"}),
                    usage=Usage.model_validate({"input_tokens": 321}),
                )
            if request.metadata.get("capability") != "conversation":
                return checkpoint(request)
            return response(request, "verified result")

        def get_response(self, response_id):
            queries.append(response_id)
            if poll_result == "disconnected":
                raise IncompleteRead(b"")
            completed = response(decisions[0], '{"threshold_tokens":512000,"reason":"保留证据"}')
            return completed.model_copy(update={
                "id": "resp_other_decision" if poll_result == "foreign" else response_id,
                "usage": Usage.model_validate({"output_tokens": 17}),
            })

    events = list(run(root, Provider(), compress=True))
    snapshot = next(event.metadata["context_snapshot"] for event in events if event.type == "context_window")
    assert events[-1].metadata["status"] == "completed", events[-1].error
    assert len(decisions) == 1 and queries == ["resp_window_decision_running"]
    assert snapshot["compression_threshold"] == (512_000 if poll_result == "completed" else 384_000)
    assert snapshot["context_policy"]["decision_status"] == ("applied" if poll_result == "completed" else "fallback")
    usage = require_present(events[-1].usage)
    assert usage["provider_request_count"] == len(requests)
    assert usage["input_tokens"] >= 321


@pytest.mark.parametrize(("model", "input_limit", "expected"), [
    ("fake", 600_000, 512_000), ("new-model", 600_000, 384_000), ("fake", 100_000, 93_750),
])
def test_decision_wait_resume_uses_run_mode_and_validates_registered_threshold(root, model, input_limit, expected):
    from run.tools.user_decisions import DecisionStore

    cards, integration, question_id = stored_question(root)
    cards.append("web", "s1", integration.id, "user_text", {"text": "原始任务"}, level="initial")
    integration.request_started(context_window={
        "context_policy": {"mode": "auto", "scope": "run", "run_id": "run_decision_test", "decision_status": "applied"},
        "runtime_model": ["kemo", "fake", "fake", "fake"],
        "input_limit_tokens": 600_000, "compression_threshold": 512_000,
    })
    integration.request_finished(continuation_required=True)
    with cards.db(write=True) as db:
        db.execute("UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost'")
    DecisionStore(cards).settle("web", "s1", question_id, status="answered", option_id="pg")
    service = WebRunService(root)
    service.patch_global_config({"agents": {"context_compression_mode": "fixed_ratio"}})
    if model != "fake":
        service.patch_user_config("alice", {"provider": {"model": model}})

    class Provider(AutoProvider):
        def create(self, request):
            assert request.model == model and "PostgreSQL" in request.model_dump_json()
            return response(request, "恢复后完成")

    provider = Provider()
    provider.input_limit = input_limit
    events = execute(root, provider, _resume_decision_integration=integration.id, prompt="")
    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()
    windows = [event.metadata["context_snapshot"] for event in events if event.type == "context_window"]
    assert len(windows) == 1 and windows[0]["input_limit_tokens"] == input_limit
    assert windows[0]["compression_threshold"] == expected
    assert windows[0]["context_policy"]["mode"] == "auto"
    assert windows[0]["context_policy"]["run_id"] == "run_decision_test"
    assert len([card for card in cards.raw_page("web", "s1") if card.raw_kind == "tool_call"]) == 1


def test_decision_wait_resume_preserves_the_pending_auto_recheck(root, monkeypatch):
    from run.tools.user_decisions import DecisionStore

    cards, integration, question_id = stored_question(root)
    card = cards.append("web", "s1", integration.id, "user_text", {"text": "原始任务"}, level="initial")
    integration.request_started(context_window={
        "context_policy": {"mode": "auto", "scope": "run", "run_id": "run_decision_test",
                           "decision_status": "no_room"},
        "runtime_model": ["kemo", "fake", "fake", "fake"],
        "input_limit_tokens": 32_000, "compression_threshold": None,
    }, context_recheck=(31_000, card.seq))
    integration.request_finished(continuation_required=True)
    with cards.db(write=True) as db:
        db.execute("UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost'")
    DecisionStore(cards).settle("web", "s1", question_id, status="answered", option_id="pg")
    monkeypatch.setattr("run.conversation.main_orchestration.read_dynamic_tail",
                        lambda *args, **kwargs: {"state": " state" * 28_000})

    class Provider(AutoProvider):
        input_limit = 32_000

        def create(self, request):
            assert request.metadata.get("capability") == "conversation"
            assert "PostgreSQL" in request.model_dump_json()
            return response(request, "恢复后完成")

    events = execute(root, Provider(), _resume_decision_integration=integration.id, prompt="")
    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()
    snapshot, = [event.metadata["context_snapshot"] for event in events if event.type == "context_window"]
    assert 28_000 < max(snapshot["wire_tokens"], snapshot["total_tokens"]) < 31_000
    assert snapshot["context_policy"]["run_id"] == "run_decision_test"
    assert snapshot["context_policy"]["decision_status"] == "no_room"
    assert snapshot["compression_threshold"] is None
    with cards.db() as db:
        record = json.loads(db.execute("SELECT record_json FROM card_integrations").fetchone()[0])
    assert record["context_recheck"] == [31_000, card.seq]


def test_legacy_zero_still_means_fixed_ratio_and_invalid_mode_is_not_written(root):
    service = WebRunService(root)
    service.patch_global_config({"agents": {"max_active_context_tokens": 0}})
    readback = context_status({"user": "alice", "source": "web", "session_id": "s1"}, root=root)["context"]
    assert readback["context_policy"] == {"mode": "fixed_ratio", "scope": "default"}
    for mode in ("unknown", "soft_limit"):
        with pytest.raises(InvalidRequestError):
            service.patch_global_config({"agents": {"context_compression_mode": mode}})
    assert "context_compression_mode" not in service.global_config()["config"]["agents"]


@pytest.mark.parametrize("decision", ["bad_json", "output_truncated", "stale", "cancelled"])
def test_auto_optional_decision_does_not_undo_the_checkpoint(root, decision):
    enable_auto(root)
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s1")
    add(cards, text="old context " * 1600)
    mailbox = GuidanceMailbox()
    cancelled = threading.Event()
    requests = []

    class Provider(AutoProvider):
        def create(self, request):
            requests.append(request)
            if request.metadata.get("purpose") == "context_window_decision":
                if decision == "output_truncated":
                    return KemoResponse(
                        request_id=request.request_id, model=request.model, status=ResponseStatus.INCOMPLETE,
                        incomplete_details=IncompleteDetails(reason=IncompleteReason.OUTPUT_TRUNCATED),
                    )
                if decision == "cancelled":
                    cancelled.set()
                if decision == "stale":
                    mailbox.offer("新的用户引导")
                text = '{"threshold_tokens":512000,"reason":"保留证据"}'
                return response(request, text + " trailing" if decision == "bad_json" else text)
            if request.metadata.get("capability") != "conversation":
                return checkpoint(request)
            return response(request, "verified result")

    from run.engine import iter_request_events
    events = list(iter_request_events(
        {"user": "alice", "source": "web", "session_id": "s1", "prompt": "继续",
         "compress": True, "_guidance_queue": mailbox},
        root=root, provider_factory=lambda _: Provider(), cancel_event=cancelled,
    ))
    windows = [event.metadata["context_snapshot"] for event in events if event.type == "context_window"]
    assert cards.snapshot("web", "s1").view_epoch == 1
    assert sum(request.metadata.get("purpose") == "context_window_decision" for request in requests) == 1
    if decision == "cancelled":
        assert events[-1].metadata["status"] == "cancelled"
        assert not windows
    else:
        assert events[-1].metadata["status"] == "completed", events[-1].error
        assert windows[0]["compression_threshold"] == 384_000
        assert windows[0]["context_policy"]["decision_status"] == ("stale" if decision == "stale" else "fallback")
        if decision == "stale":
            assert any(event.type == "guidance_applied" for event in events)


def test_suspended_auto_only_rechecks_new_history_but_keeps_hard_capacity_guard(store):
    for _ in range(8):
        add(store, text=" history" * 400)
    options: dict[str, Any] = dict(system_prompt="", tools=[], dynamic_tail=dict, input_limit=2_000,
                                   summarize=lambda _: summary())
    first = prepare_request(store, "web", "s1", **options)
    assert first.compaction is not None
    used = max(first.occupancy.total, first.wire_tokens)
    options["dynamic_tail"] = lambda: {"state": " more" * 800}
    grown = prepare_request(store, "web", "s1", skip_preventative=True, **options)
    grown_used = max(grown.occupancy.total, grown.wire_tokens)
    assert grown_used > used
    limit = grown_used + (grown_used - used) // 2
    policy = ContextPolicy.from_settings({"context_compression_mode": "auto"}, limit)
    policy.defer_auto(limit, used, first.snapshot.history.last_seq, reason="no room")
    options.update(context_policy=policy, input_limit=limit)
    repeated = prepare_request(store, "web", "s1", **options)
    assert (used + limit) // 2 <= max(repeated.occupancy.total, repeated.wire_tokens) < limit
    assert repeated.compaction is None and not repeated.auto_rechecked
    assert repeated.snapshot.history.view_epoch == first.snapshot.history.view_epoch

    options["dynamic_tail"] = dict
    add(store, text=" new" * 3_000)
    required = prepare_request(store, "web", "s1", skip_preventative=True, **options)
    assert required.compaction is not None and not required.auto_rechecked
    assert required.compression_threshold is None
    assert max(required.occupancy.total, required.wire_tokens) <= limit
