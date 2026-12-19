from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from queue import Queue
import threading

from fastapi.testclient import TestClient
import pytest
import yaml

from provider.protocol.enums import IncompleteReason, ResponseStatus, StreamEventType
from provider.protocol.models import IncompleteDetails, KemoResponse, MessageItem, text_from_content
from provider.protocol.streaming import ProviderStreamEvent
from provider.schema import ProviderError
from run.cards import CardStore, IntegrationStore, compact, estimate_tokens, json_text
from run.conversation import GuidanceMailbox
from run.conversation.guidance import QueuedGuidance
from run.conversation.main_orchestration import run_conversation
from run.tasks import PlanStore, normalize_plan
from run.conversation import TodoError, session_todo
from run.conversation.todo import TodoPolicy, TodoRequest, TodoStore
from run.tools import ToolRegistry, discover_tools
from tests.cards.test_runtime import call, definition, response, root, run
from tests.cards.test_store import summary
from web.app import create_app
from web.service import WebRunService
from tests.type_assertions import require_present


TOOLS = discover_tools(Path(__file__).resolve().parents[2], "alice")
CHECK = {"command": "echo scope-checked", "working_dir": "."}


def configure(root, *, strict=False, artifact="", retries=0, corrections=2):
    check = {**CHECK, **({"artifact": artifact} if artifact else {})}
    values = {"mode": "strict" if strict else "assisted", "max_corrections": corrections,
              **({"checks": {"smoke": check}} if strict else {})}
    (root / "config" / "global_config.yaml").write_text(yaml.safe_dump({
        "long_task": {"todo": values}, "provider_runtime": {"max_retries": retries},
    }), encoding="utf-8")
    return TodoPolicy.from_config({"long_task": {"todo": values}})


def patch(number, revision, *changes, goal=None):
    return call("todo", f"callid_todo_{number}", action="apply", expected_revision=revision,
                changes=list(changes), **({"goal": goal} if goal is not None else {}))


def add(key, *, required=True):
    return {"op": "add", "id": key, "title": f"操作 {key}", "required": required}


def complete(key, *checks):
    return {"op": "request_complete", "id": key, "check_ids": list(checks)}


def settle_check(integration, identifier, *, arguments=CHECK, status="completed", exit_code=0):
    execution, _ = integration.register_tool(identifier, {"name": "shell", "arguments": arguments})
    card = integration.tool_result(execution["execution_id"], {
        "ok": exit_code == 0, "result": {"ok": exit_code == 0, "exit_code": exit_code},
    }, status=status, duration_ms=1)
    integration.request_finished(accepted_seq=card.seq)
    return card


def tail(request):
    for item in reversed(request.input):
        if isinstance(item, MessageItem):
            text = text_from_content(item.content)
            if text.startswith("[CardStream dynamic_tail:"):
                return json.loads(text.split("\n", 1)[1]).get("run_todo", {})
    return {}


def test_todo_exhausted_corrections_end_without_completing_open_steps(root):
    configure(root)
    mailbox = GuidanceMailbox()
    followups = []
    requests = 0

    class Provider:
        def create(self, request):
            nonlocal requests
            requests += 1
            state = tail(request)
            if requests == 1:
                assert state["state"] == "not_created" and state["can_create"] and state["revision"] == 0
                return response(request, "", [patch(1, 0, add("build"), add("verify", required=False),
                                                    goal="生成产物")])
            if requests == 2:
                return response(request, "", [patch(2, state["revision"], complete("build"))])
            assert requests <= 5
            assert state["open"] == 1
            if note := state.get("followup"):
                followups.append(note)
                assert "request_complete" in note["message"]
            return response(request, "只完成了第一步却声称完成")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")], run_id="run_limited", _guidance_queue=mailbox))
    final = events[-1].metadata
    assert final["status"] == "limited" and final["stop_reason"] == "no_progress_limit", events[-1]
    assert not final["final_item_ids"] and not final["retryable"]
    assert requests == 5 and not mailbox.accepting
    assert len(followups) == 2 and len({note["id"] for note in followups}) == 2
    board = session_todo(root, "alice", "web", "s1")
    assert final["run_id"] == board["run_id"] == "run_limited"
    assert final["integration_id"] == board["integration_id"]
    assert board["finished"] and board["gate_reason"] == "no_progress_limit"
    assert [item["status"] for item in board["items"]] == ["completed", "pending"]
    assert not any(card.raw_level == "final" for card in CardStore(root, "alice").raw_page("web", "s1"))


def test_only_first_completion_of_a_step_resets_corrections(root):
    configure(root, corrections=1)
    n = 0

    class Provider:
        def create(self, request):
            nonlocal n
            n += 1
            state = tail(request)
            if n == 1:
                return response(request, "", [patch(1, 0, add("build"), add("verify"), goal="生成产物")])
            if n in (3, 5):
                assert state["followup"]["reason"] == "todo_incomplete"
            if n in (3, 6):
                return response(request, "", [patch(n, state["revision"], complete("build"))])
            if n == 5:
                return response(request, "", [patch(n, state["revision"], {
                    "op": "update", "id": "build", "title": "改名并重开",
                }, goal="生成并验收产物")])
            assert n <= 7
            return response(request, "尝试收尾")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    assert n == 7 and events[-1].metadata["stop_reason"] == "no_progress_limit"
    board = session_todo(root, "alice", "web", "s1")
    assert board["goal"] == "生成并验收产物" and board["goal_revision"] == 1
    assert [item["status"] for item in board["items"]] == ["completed", "pending"]


def test_todo_replans_without_guidance_and_waits_for_replacement_step(root):
    configure(root)
    goal = "检查配置并验证结果"
    revised = "检查配置并用本地校验验证结果"
    replace = {"op": "supersede", "id": "remote", "reason": "本地校验覆盖相同的验证范围"}
    n = 0

    class Provider:
        def create(self, request):
            nonlocal n
            n += 1
            state = tail(request)
            if n == 1:
                return response(request, "", [patch(n, 0, add("read"), add("remote"), goal=goal)])
            if n == 2:
                return response(request, "", [patch(n, 1, complete("read"))])
            if n == 3:
                return response(request, "", [patch(n, 2, replace, goal=revised)])
            if n == 4:
                assert state["revision"] == 2 and state["goal"] == goal and state["open"] == 1
                return response(request, "", [patch(n, 2, replace, add("local"), goal=revised)])
            if n == 5:
                assert state["revision"] == 3 and state["goal"] == revised
                assert not state["needs_review"] and state["completed"] == state["open"] == 1
                assert [(item["id"], item["status"]) for item in state["items"]] == [
                    ("local", "pending"), ("read", "completed"),
                ]
                return response(request, "尝试在新步骤验收前收尾")
            if n == 6:
                assert state["followup"]["reason"] == "todo_incomplete"
                return response(request, "", [patch(n, state["revision"], complete("local"))])
            assert n == 7
            return response(request, "已检查配置，本地校验通过。")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    assert events[-1].metadata["status"] == "completed", events[-1]
    assert [event.result["ok"] for event in events if event.type == "tool_call_result"] == [
        True, True, False, True, True,
    ]
    board = session_todo(root, "alice", "web", "s1")
    assert [(item["id"], item["status"]) for item in board["items"]] == [
        ("read", "completed"), ("remote", "superseded"), ("local", "completed"),
    ]
    assert board["items"][1]["reason"] == replace["reason"]


def test_todo_schema_repair_shows_how_to_request_completion_on_the_next_model_call(root):
    configure(root)
    requests = []
    marker = "private-todo-argument-value"

    class Provider:
        def stream(self, request):
            requests.append(request)
            n = len(requests)
            state = tail(request)
            event_type = StreamEventType.RESPONSE_COMPLETED
            if n == 1:
                result = response(request, "", [patch(n, 0, add("verify"), goal="验收产物")])
            elif n == 2:
                assert state["revision"] == state["open"] == 1
                result = KemoResponse(
                    request_id=request.request_id, model=request.model,
                    status=ResponseStatus.INCOMPLETE, output=[],
                    incomplete_details=IncompleteDetails(reason=IncompleteReason.INVALID_TOOL_ARGUMENTS, details={
                        "invalid_tool_calls": [{
                            "name": "todo", "call_id": "callid_rejected",
                            "arguments_raw": json.dumps({"changes": [{
                                "id": "verify", "op": "update", "status": "completed", "title": marker,
                            }]}),
                            "validation_error": {"errors": [{"kind": "enum", "path": "arguments.changes[0].status"}]},
                        }],
                    }),
                )
                event_type = StreamEventType.RESPONSE_INCOMPLETE
            elif n == 3:
                assert state["revision"] == state["open"] == 1
                hint = request.system_prompt.split("[provider_tool_argument_repair]", 1)[1]
                assert "todo.arguments.changes[0].status" in hint
                assert "op=request_complete" in hint and "省略 status" in hint
                assert marker not in request.system_prompt
                result = response(request, "", [patch(n, state["revision"], complete("verify"))])
            else:
                assert n == 4 and state["completed"] == 1 and state["open"] == 0
                assert "provider_tool_argument_repair" not in request.system_prompt
                result = response(request, "验收完成。")
            yield ProviderStreamEvent(
                type=event_type, sequence=0, request_id=request.request_id, response_id=result.id, response=result,
            )

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")], stream=True))
    final = events[-1].metadata
    assert final["status"] == "completed" and final["tool_argument_retries"] == 1, events[-1]
    assert [e.tool_call_id for e in events if e.type == "tool_call_start"] == ["callid_todo_1", "callid_todo_3"]


def test_explicit_end_is_versioned_and_preserves_unfinished_steps(root):
    configure(root)
    path = root / "config" / "global_config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["history"] = {"consecutive_tool_fail_limit": 1}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            n = len(requests)
            state = tail(request)
            assert any(tool.name == "todo" for tool in request.tools)
            if n == 1:
                return response(request, "", [patch(1, 0, add("done"), add("open"), goal="核对产物")])
            if n == 2:
                return response(request, "", [patch(2, state["revision"], complete("done"),
                                                    {"op": "block", "id": "open", "reason": "缺少资料"})])
            assert n in (3, 4, 5)
            options = {} if n == 4 else {"reason": "需要等待外部资料"}
            return response(request, "", [call("todo", f"callid_end_{n}", action="end",
                                               expected_revision=1 if n == 3 else state["revision"], **options)])

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    final = events[-1].metadata
    assert final["status"] == "limited" and final["final_item_ids"] == [], events[-1]
    assert final["stop_reason"] == "todo_ended" and final["todo_end_reason"] == "需要等待外部资料"
    board = session_todo(root, "alice", "web", "s1")
    assert board["finished"] and board["end_reason"] == final["todo_end_reason"]
    assert [item["status"] for item in board["items"]] == ["completed", "blocked"]
    assert [event.result["ok"] for event in events if event.type == "tool_call_result"] == [
        True, True, False, False, True,
    ]


def test_plan_creation_does_not_close_run_with_todo_and_both_are_in_dynamic_tail(root):
    configure(root)
    requests = []

    def create_plan(**_):
        plan = PlanStore(root, "alice").create(normalize_plan(
            title="持久任务分解", description="由用户批准", user="alice", source="web", session_id="s1",
            steps=[{"step_id": "step_1", "title": "检查计划", "description": "确认目标"}],
        ))
        return {"ok": True, "status": "completed", "data": {"action": "create"},
                "plan": {"plan_id": plan["plan_id"], "status": plan["status"], "auto_accept": False}}

    class Provider:
        def create(self, request):
            requests.append(request)
            n = len(requests)
            if n == 1:
                return response(request, "", [patch(1, 0, add("review"), goal="评审方案")])
            if n == 2:
                return response(request, "", [call("subagent_dispatch", "callid_plan", action="call",
                                                   agent="task_plan", wait=True)])
            state = tail(request)
            if n == 3:
                return response(request, "不等评审直接结束")
            if n == 4:
                assert state["followup"]["reason"] == "todo_incomplete"
                dynamic = json.loads(text_from_content(request.input[-1].content).split("\n", 1)[1])
                assert "持久任务分解" in dynamic["task_plan"]["text"]
                return response(request, "", [patch(2, state["revision"], complete("review"))])
            assert n == 5
            return response(request, "已评审")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo"),
        definition(root, create_plan, name="subagent_dispatch")]))
    assert events[-1].metadata["status"] == "completed", events[-1].to_dict()


def test_strict_run_uses_real_shell_receipt_and_scope_bound_terminal_api(root):
    configure(root, strict=True, artifact="result.txt")
    (root / "users" / "bob").mkdir()
    download = root / "users" / "alice" / "download"
    download.mkdir()
    (download / "result.txt").write_text("actual artifact", encoding="utf-8")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            n = len(requests)
            if n == 1:
                assert tail(request)["checks"]["smoke"]["command"] == CHECK["command"]
                assert CHECK["command"] not in request.system_prompt
                return response(request, "", [patch(1, 0, add("check"), goal="验收产物")])
            if n == 2:
                return response(request, "", [call("shell", "callid_shell", **CHECK)])
            if n == 3:
                assert tail(request)["checks_passed"] == ["smoke"]
                return response(request, "", [patch(2, 1, complete("check", "smoke"))])
            assert n == 4 and tail(request)["completed"] == 1
            return response(request, "验收通过")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo"), TOOLS.get("shell")], run_id="run_todo"))
    assert events[-1].metadata["status"] == "completed", events[-1]
    receipts = [event for event in events if event.tool_name == "shell" and event.type == "tool_call_result"
                and not event.metadata["execution_live"]]
    assert len(receipts) == 1 and receipts[0].result["result"]["exit_code"] == 0
    with TestClient(create_app(service=WebRunService(root)), base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        url = "/api/users/alice/sessions/s1/todo"
        result = client.get(url)
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        board = result.json()["board"]
        assert board["finished"] and board["run_status"] == "completed" and board["run_id"] == "run_todo"
        item, = board["items"]
        assert item["verification"] == "passed"
        assert item["evidence"][0]["execution_id"] == receipts[0].metadata["execution_id"]
        identifier = {"integration_id": board["integration_id"]}
        assert client.get(url, params=identifier).json()["board"] == board
        assert client.get(url, params={**identifier, "source": "app"}).json() == {"board": None}
        assert client.get(url.replace("alice", "bob"), params=identifier).json() == {"board": None}
        assert client.get(url.replace("/s1/", "/s2/"), params=identifier).json() == {"board": None}

        store = CardStore(root, "alice")
        plain = IntegrationStore(store, "web", "s1", "plain")
        plain.start()
        store.append("web", "s1", plain.id, "user_text", {"text": "下一轮"},
                     level="initial", event_key=f"{plain.id}:initial")
        plain.finish("failed")
        history_url = url.replace("/todo", "/history")
        page = client.get(history_url, params={"limit": 1}).json()
        assert [(i["integration_id"], i["has_todo"]) for i in page["integrations"]] == [
            (plain.id, False),
        ]
        page = client.get(history_url, params={
            "before": page["pagination"]["first_seq"] - 1, "limit": 1,
        }).json()
        assert [(i["integration_id"], i["has_todo"]) for i in page["integrations"]] == [
            (board["integration_id"], True),
        ]
        assert "todo_board" not in page["integrations"][0]


def test_reopened_strict_step_needs_a_fresh_check_without_unblocking_other_shell_calls(root):
    configure(root, strict=True)
    requests = []
    side_effect = {"command": "echo once >> counter.txt", "working_dir": "."}

    class Provider:
        def create(self, request):
            requests.append(request)
            n = len(requests)
            state = tail(request)
            if n == 1:
                calls = [patch(1, 0, add("step"), goal="重新验收")]
            elif n == 2:
                calls = [call("shell", "callid_other", **side_effect), call("shell", "callid_first", **CHECK)]
            elif n == 3:
                calls = [call("todo", "callid_todo_2", action="apply", changes=[complete("step", "smoke")])]
            elif n == 4:
                assert state["open"] == 0
                calls = [patch(3, state["revision"], {"op": "update", "id": "step", "title": "重新核对",
                                                      "status": "in_progress"})]
            elif n == 5:
                assert state["open"] == 1 and state["checks_need_refresh"] == ["smoke"]
                calls = [call("todo", "callid_todo_4", action="apply", changes=[complete("step", "smoke")])]
            elif n == 6:
                return response(request, "用旧回执尝试提前收尾")
            elif n == 7:
                assert state["followup"]["reason"] == "todo_incomplete"
                calls = [call("shell", "callid_blocked", **side_effect), call("shell", "callid_second", **CHECK)]
            elif n == 8:
                assert not state["checks_need_refresh"]
                calls = [call("todo", "callid_todo_5", action="apply", changes=[complete("step", "smoke")])]
            else:
                assert n == 9 and state["open"] == 0
                return response(request, "重新验收通过")
            return response(request, "", calls)

    events = list(run(root, Provider(), tools=[TOOLS.get("todo"), TOOLS.get("shell")]))
    assert events[-1].metadata["status"] == "completed", events[-1]
    item, = session_todo(root, "alice", "web", "s1")["items"]
    assert item["evidence"][0]["call_id"] == "callid_second"
    assert (root / "counter.txt").read_text().split() == ["once"]
    results = {event.tool_call_id: event for event in events if event.type == "tool_call_result"}
    assert "需要新的回执" in results["callid_todo_4"].result["error"]["message"]
    assert results["callid_blocked"].metadata["status"] == "duplicate_blocked"


def test_relative_artifact_loss_and_duplicate_or_later_failed_receipts_do_not_pass(root):
    policy = configure(root, strict=True, artifact="out.txt")
    download = root / "users" / "alice" / "download"
    download.mkdir()
    artifact = download / "out.txt"
    artifact.write_text("result", encoding="utf-8")
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    cancel = threading.Event()
    todo.apply("apply", cancel_event=cancel, expected_revision=0, goal="产物",
               changes=[add("result")])

    settle_check(integration, "duplicate", status="duplicate_reused")
    rejected = todo.apply("apply", cancel_event=cancel, expected_revision=1, changes=[complete("result", "smoke")])
    assert not rejected["ok"] and rejected["revision"] == 1
    assert rejected["results"][0]["error"]["code"] == "todo_evidence_missing"
    settle_check(integration, "real_success")
    todo.apply("apply", cancel_event=cancel, expected_revision=1, changes=[complete("result", "smoke")])
    assert todo.gate()[1] == ""
    assert todo.tail(20_000)["state"] == "ready_to_finish"
    artifact.write_bytes(b"")
    assert todo.tail(20_000)["state"] == "active"
    assert todo.gate()[1] == "todo_verification_failed"
    artifact.write_text("new result", encoding="utf-8")
    settle_check(integration, "real_failure", status="failed", exit_code=1)
    assert todo.gate()[1] == "todo_verification_failed"


def test_strict_batch_commits_only_proven_items_and_preserves_rejected_items(root):
    other_check = {**CHECK, "command": "echo second-check"}
    policy = TodoPolicy.from_config({"long_task": {"todo": {"mode": "strict", "checks": {
        "smoke": CHECK, "other": {**other_check, "artifact": "output.txt"},
    }}}})
    download = root / "users" / "alice" / "download"
    download.mkdir()
    (download / "output.txt").write_text("proof", encoding="utf-8")
    integration = IntegrationStore(CardStore(root, "alice"), "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    cancel = threading.Event()

    def apply(revision, *changes, goal=None):
        return todo.apply("apply", cancel_event=cancel, expected_revision=revision, changes=changes, goal=goal)

    def board():
        return todo.apply("get", cancel_event=cancel)["board"]

    apply(0, *(add(key) for key in ("a", "b", "c")), goal="验收三个步骤")
    apply(1, {"op": "block", "id": "b", "reason": "缺少验收文件"})
    smoke = settle_check(integration, "smoke")
    settle_check(integration, "other", arguments=other_check)
    before = board()
    with pytest.raises(TodoError, match="request_complete"):
        apply(2, {"op": "update", "id": "a", "status": "in_progress"},
              {"op": "update", "id": "b", "status": "completed"})
    assert board() == before
    for invalid in (
        [complete("a", "smoke"), complete("b"), complete("missing", "smoke")],
        [complete("a", "smoke"), complete("a", "smoke")],
        [complete("a", "smoke"), complete("b"), complete("c"), complete("d")],
    ):
        with pytest.raises(TodoError):
            apply(2, *invalid)
        assert board() == before

    (download / "output.txt").write_bytes(b"")
    result = apply(2, complete("a", "smoke"), complete("b", "other"), complete("c", "smoke"))
    assert result["ok"] and result["revision"] == 3 and result["rejected_count"] == 1
    assert (result["total"], result["completed"], result["open"]) == (3, 2, 1)
    assert [(row["id"], row["status"]) for row in result["results"]] == [
        ("a", "completed"), ("b", "rejected"), ("c", "completed"),
    ]
    assert result["results"][1]["error"]["code"] == "todo_evidence_missing"
    assert [row["id"] for row in result["items"]] == ["a", "c"]
    saved = board()
    assert saved["revision"] == 3 and saved["items"][1] == before["items"][1]
    assert saved["items"][0]["evidence"][0]["seq"] == smoke.seq

    apply(3, {"op": "update", "id": "a", "status": "in_progress"})
    before = board()
    rejected = apply(4, complete("a", "smoke"), complete("b", "unknown"))
    assert not rejected["ok"] and rejected["revision"] == 4 and rejected["rejected_count"] == 2
    assert board() == before
    (download / "output.txt").write_text("proof", encoding="utf-8")
    result = apply(4, complete("a", "smoke"), complete("b", "other"))
    assert result["ok"] and result["revision"] == 5 and result["rejected_count"] == 1
    assert board()["items"][0] == before["items"][0]


def test_only_new_strict_proof_refreshes_exhausted_corrections(root):
    policy = configure(root, strict=True, corrections=1)
    integration = IntegrationStore(CardStore(root, "alice"), "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    todo.apply("apply", cancel_event=threading.Event(), expected_revision=0,
               goal="验收产物", changes=[add("check")])

    def correct():
        revision, reason, proof_seq = todo.gate()
        assert reason == "todo_incomplete"
        return todo.correct(revision, reason, proof_seq=proof_seq)

    assert correct()
    assert not correct()
    settle_check(integration, "duplicate", status="duplicate_reused")
    assert not correct()
    settle_check(integration, "fresh")
    assert correct()
    assert not correct()


def test_followup_is_retained_across_provider_retry_and_then_acknowledged(root):
    configure(root, retries=1)
    requests, identities = [], []

    class Provider:
        def create(self, request):
            requests.append(request)
            n = len(requests)
            if n == 1:
                return response(request, "", [patch(1, 0, add("step"), goal="完成工作")])
            if n == 2:
                return response(request, "过早结束")
            if n in (3, 4):
                identities.append(tail(request)["followup"]["id"])
                if n == 3:
                    raise ProviderError("test transient", category="upstream_error", status_code=503)
                return response(request, "", [patch(2, 1, complete("step"))])
            assert n == 5 and "followup" not in tail(request)
            return response(request, "实际完成")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    assert events[-1].metadata["status"] == "completed", events[-1]
    assert len(identities) == 2 and identities[0] == identities[1]
    assert [event.tool_name for event in events if event.type == "tool_call_start"] == ["todo", "todo"]


@pytest.mark.parametrize("empty", [False, True])
def test_provider_retry_exhaustion_preserves_todo_without_replaying_tools(root, empty, monkeypatch):
    configure(root, retries=1)
    monkeypatch.setattr("provider.retry.RetryManager.delay", lambda *args, **kwargs: 0)
    n = 0

    class Provider:
        def create(self, request):
            nonlocal n
            n += 1
            if n == 1:
                return response(request, "", [patch(1, 0, add("build"), goal="生成产物")])
            if empty:
                return response(request, " \n ")
            raise ProviderError("unavailable", category="upstream_error", status_code=503)

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    assert n == 3 and events[-1].type == "error" and events[-1].metadata["status"] == "failed"
    failure = require_present(events[-1].error)
    assert failure["retry_budget_exhausted"]
    if empty:
        assert failure["code"] == "missing_final_answer"
    assert [event.tool_name for event in events if event.type == "tool_call_start"] == ["todo"]
    board = session_todo(root, "alice", "web", "s1")
    assert board["finished"] and board["gate_reason"] == "run_retry_exhausted"
    assert board["items"][0]["status"] == "pending"


def test_execution_guidance_can_confirm_the_same_goal_and_complete_normally(root):
    configure(root)
    goal = "检查 Arke 当前版本并完成软件更新"
    mailbox = GuidanceMailbox()
    n = 0
    reviewed_revision = 0

    class Provider:
        def create(self, request):
            nonlocal n, reviewed_revision
            n += 1
            state = tail(request)
            if n == 1:
                return response(request, "", [patch(1, 0, add("check"), add("update"), goal=goal)])
            if n == 2:
                assert mailbox.offer("有代理啊")[0]
                return response(request, "按原目标继续")
            if n == 3:
                assert state["state"] == "needs_review" and not state["can_create"]
                assert state["needs_review"] and state["goal"] == goal
                assert "原样提交 goal" in state["review_hint"]
                return response(request, "", [patch(3, state["revision"], complete("check"), complete("update"))])
            if n == 4:
                assert state["open"] == 0 and state["needs_review"]
                reviewed_revision = state["revision"]
                return response(request, "看起来已经更新完成")
            if n == 5:
                assert state["followup"]["reason"] == "todo_goal_review"
                return response(request, "", [call("todo", "callid_end", action="end",
                                                    expected_revision=state["revision"], reason="没有剩余事项")])
            if n == 6:
                assert state["revision"] == reviewed_revision and state["needs_review"]
                return response(request, "", [patch(6, state["revision"], goal=state["goal"])])
            assert n == 7
            assert not state["needs_review"] and state["completed"] == 2
            return response(request, "已更新并确认版本。")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")], _guidance_queue=mailbox))
    assert events[-1].metadata["status"] == "completed", events[-1]
    board = session_todo(root, "alice", "web", "s1")
    assert board["goal"] == goal and board["finished"] and board["end_reason"] is None
    assert not board["needs_review"]
    assert [event.result["ok"] for event in events if event.type == "tool_call_result"] == [
        True, True, False, True,
    ]
    cards = CardStore(root, "alice").raw_page("web", "s1")
    assert [card.raw_payload["text"] for card in cards if card.raw_level == "final"] == ["已更新并确认版本。"]


def test_guidance_at_exhaustion_precedes_terminal_commit(root):
    configure(root, corrections=1)
    n = 0

    class Mailbox(GuidanceMailbox):
        def drain_or_close(self):
            if n == 3:
                assert self.offer("改为新目标，只做核对")[0]
            return super().drain_or_close()

    class Provider:
        def create(self, request):
            nonlocal n
            n += 1
            state = tail(request)
            if n == 1:
                return response(request, "", [patch(1, 0, add("old"), goal="原目标")])
            if n == 2:
                return response(request, "旧目标未完")
            if n == 3:
                assert state["followup"]["reason"] == "todo_incomplete"
                return response(request, "需要处理用户的新引导")
            if n == 4:
                assert state["needs_review"] and state["goal_revision"] == 2
                return response(request, "", [patch(2, state["revision"], {
                    "op": "supersede", "id": "old", "reason": "用户调整目标",
                }, add("new"), goal="只做核对")])
            if n == 5:
                return response(request, "", [patch(3, state["revision"], complete("new"))])
            assert n == 6
            return response(request, "已核对")

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")], _guidance_queue=Mailbox()))
    assert events[-1].metadata["status"] == "completed", events[-1]
    board = session_todo(root, "alice", "web", "s1")
    assert [item["status"] for item in board["items"]] == ["superseded", "completed"]
    assert board["items"][1]["verification"] == "unverified" and not board["needs_review"]


@pytest.mark.parametrize("at_commit", [False, True])
def test_cancel_wins_before_correction_request_or_limited_commit(root, at_commit):
    configure(root, corrections=1)
    cancel = threading.Event()
    calls = []

    class Mailbox(GuidanceMailbox):
        def drain_or_close(self):
            if at_commit:
                cancel.set()
            return super().drain_or_close()

    class Provider:
        def create(self, request):
            calls.append(request)
            if len(calls) == 1:
                return response(request, "", [patch(1, 0, add("check"), goal="测试取消")])
            return response(request, "尚未完成")

    requests = run_conversation(
        {"user": "alice", "source": "web", "session_id": "s1", "prompt": "任务",
         "_guidance_queue": Mailbox()},
        root=root, provider_factory=lambda _: Provider(),
        tool_registry_factory=lambda *_: ToolRegistry({"todo": TOOLS.get("todo")}),
        cancel_event=cancel,
    )
    event = None
    for event in requests:
        if not at_commit and event.type == "context_window" and len(calls) == 2:
            cancel.set()
    assert event is not None
    assert len(calls) == (3 if at_commit else 2) and event.metadata["status"] == "cancelled"
    assert session_todo(root, "alice", "web", "s1")["items"][0]["status"] == "pending"


@pytest.mark.parametrize("strict", [False, True])
def test_create_and_continue_from_dynamic_tail_without_get(root, strict):
    policy = configure(root, strict=strict)
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    cancel = threading.Event()
    initial = todo.tail(20_000)
    assert initial.get("total", 0) == 0
    if strict:
        assert initial["revision"] == 0 and initial["checks"]
        with store.db(write=True) as db:
            todo.steer(1, transaction=db)
        initial = todo.tail(20_000)
        assert initial["revision"] == 1 and not initial["total"]
        with pytest.raises(TodoError, match="版本冲突"):
            todo.apply("apply", cancel_event=cancel, expected_revision=0, goal="旧请求", changes=[add("old")])
    with pytest.raises(TodoError, match="缺少宿主绑定") as missing:
        todo.apply("apply", cancel_event=cancel, goal="目标", changes=[add("a")])
    assert "get" not in str(missing.value)
    todo.apply("apply", cancel_event=cancel, expected_revision=initial.get("revision", 0),
               goal="目标", changes=[add("a")])
    current = todo.tail(20_000)
    with pytest.raises(TodoError, match="已挂载.*不能重复创建") as duplicate:
        todo.apply("apply", cancel_event=cancel, expected_revision=0, goal="替换目标", changes=[add("b")])
    assert f"revision={current['revision']}" in str(duplicate.value)
    assert todo.tail(20_000) == current
    todo.apply("apply", cancel_event=cancel, expected_revision=current["revision"],
               changes=[{"id": "a", "op": "update", "status": "in_progress"}])
    updated = todo.tail(20_000)
    assert updated["goal"] == "目标" and updated["items"][0]["status"] == "in_progress"
    with pytest.raises(TodoError, match="版本冲突") as stale:
        todo.apply("apply", cancel_event=cancel, expected_revision=current["revision"], changes=[add("b")])
    assert "get" not in str(stale.value) and todo.tail(20_000) == updated


def test_todo_projection_is_bounded_and_skip_does_not_complete_items(root):
    policy = configure(root)
    integration = IntegrationStore(CardStore(root, "alice"), "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    cancel = threading.Event()
    for page in range(5):
        todo.apply("apply", cancel_event=cancel, expected_revision=page, goal="完整测试" if page == 0 else None,
                   changes=[{**add(f"item_{i}"), "title": f"第 {i} 项长任务" * 15}
                            for i in range(page * 20, (page + 1) * 20)])
    todo.apply("apply", cancel_event=cancel, expected_revision=5,
               changes=[{"op": "skip", "id": "item_0", "reason": "外部输入未到"}])
    state = todo.tail(20_000)
    assert state["total"] == 100 and 0 < len(state["items"]) < 20
    assert estimate_tokens(json_text(state)) <= 1000
    assert todo.apply("get", cancel_event=cancel, offset=80)["board"]["items"][-1]["id"] == "item_99"
    assert todo.gate()[1] == "todo_incomplete"


def test_compaction_keeps_todo_and_pending_followup_in_the_same_run(root):
    policy = configure(root)
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run_1", policy)
    cancel = threading.Event()
    todo.apply("apply", cancel_event=cancel, expected_revision=0, goal="持续执行",
               changes=[add("verify")])
    before = todo.tail(20_000)
    revision, reason, proof_seq = todo.gate()
    assert todo.correct(revision, reason, proof_seq=proof_seq)
    pending = todo.tail(20_000)["followup"]
    for i in range(200):
        store.append("web", "s1", integration.id, "agent_text",
                     {"text": f"第 {i} 段运行过程" * 80}, level="interim")
    result = compact(store, "web", "s1", summarize=lambda _: summary())
    assert result.absorbed_count > 100
    reopened = TodoStore(IntegrationStore(store, "web", "s1", "i"), "run_1", policy)
    assert reopened.tail(20_000) == {**before, "followup": pending}
    reopened.acknowledge(pending["id"])
    assert reopened.tail(20_000) == before


def test_versionless_create_reopen_and_complete_reuses_intent_not_old_receipts(root):
    configure(root)
    create = {"action": "create", "goal": "核对", "changes": [add("a")]}
    finish = {"action": "apply", "changes": [complete("a")]}
    reopen = {"action": "apply", "changes": [{"op": "update", "id": "a", "status": "in_progress"}]}
    actions = [create, finish, create, reopen, finish]
    states = []

    class Provider:
        def create(self, request):
            n = len(states)
            states.append(tail(request))
            if n == len(actions):
                return response(request, "已复核")
            return response(request, "", [call("todo", f"callid_step_{n}", **actions[n])])

    events = list(run(root, Provider(), tools=[TOOLS.get("todo")]))
    assert events[-1].metadata["status"] == "completed", events[-1]
    assert [s["revision"] for s in states] == [0, 1, 2, 2, 3, 4]
    assert [s["state"] for s in states] == [
        "not_created", "active", "ready_to_finish", "ready_to_finish", "active", "ready_to_finish",
    ]
    assert [s["can_create"] for s in states] == [True, False, False, False, False, False]
    receipts = [e.result for e in events if e.type == "tool_call_result"]
    assert [r["ok"] for r in receipts] == [True, True, False, True, True]
    error = receipts[2]["error"]
    assert error["code"] == "todo_already_exists" and error["category"] == "todo_precondition"
    assert error["current_revision"] == 2 and not error["can_create"] and error["suggested_action"] == "apply"
    assert "已挂载" in error["message"] and "category" not in error["message"]
    assert "error" not in receipts[2]["result"]


@pytest.mark.parametrize("strict", [False, True])
def test_inflight_guidance_fences_empty_board_and_end_until_next_request(root, strict):
    configure(root, strict=strict)
    mailbox = GuidanceMailbox()
    states = []

    class Provider:
        def create(self, request):
            states.append(tail(request))
            n = len(states)
            if n == 1:
                assert mailbox.offer("只检查，不部署")[0]
                item = patch(1, 0, add("deploy"), goal="部署")
            elif n == 2:
                assert states[-1]["can_create"] and not states[-1]["items"]
                assert states[-1]["revision"] == int(strict)
                item = patch(2, 52, add("inspect"), goal="只检查")
            elif n == 3:
                assert mailbox.offer({"text": "保留清单", "mode": "background"})[0]
                item = call("todo", "callid_stale_end", action="end", reason="旧要求")
            else:
                assert n == 4 and states[-1]["state"] == "needs_review"
                item = call("todo", "callid_end", action="end", reason="缺少材料")
            return response(request, "", [item])

    events = list(run(root, Provider(), tools=[TOOLS.get("todo"), TOOLS.get("shell")], _guidance_queue=mailbox))
    final = events[-1].metadata
    assert final["status"] == "limited" and final["stop_reason"] == "todo_ended", events[-1]
    assert final["guidance_count"] == 2 and final["todo_end_reason"] == "缺少材料"
    receipts = [e.result for e in events if e.type == "tool_call_result"]
    assert [r.get("error", {}).get("code") for r in receipts] == [
        "todo_guidance_changed", None, "todo_guidance_changed", None,
    ]
    assert receipts[1]["result"]["revision_adjusted"]
    board = session_todo(root, "alice", "web", "s1")
    assert board["goal"] == "只检查" and [i["id"] for i in board["items"]] == ["inspect"]
    assert board["goal_revision"] == 2 + int(strict)


@pytest.mark.parametrize("status", ["completed", "limited", "failed", "cancelled", "partial"])
def test_closed_run_does_not_occupy_the_next_board(root, status):
    policy = configure(root)
    store = CardStore(root, "alice")
    previous = IntegrationStore(store, "web", "s1", "previous")
    previous.start()
    old = TodoStore(previous, "old", policy)
    cancel = threading.Event()
    old.apply("apply", expected_revision=0, goal="上轮", changes=[add("a")], cancel_event=cancel)
    if status == "completed":
        old.apply("apply", expected_revision=1, changes=[complete("a")], cancel_event=cancel)
    previous.request_started()
    previous.request_finished()
    previous.finish(status)
    history = session_todo(root, "alice", "web", "s1", integration_id="previous")
    current = IntegrationStore(store, "web", "s1", "current")
    current.start()
    todo = TodoStore(current, "new", policy)
    state = todo.tail(20_000)
    assert state["can_create"] and state["revision"] == 0
    request = TodoRequest(todo, state["revision"], state["can_create"], 0, None, 0)
    result = request("apply", goal="本轮", changes=[add("a")], cancel_event=cancel)
    assert result["revision"] == 1 and todo.tail(20_000)["goal"] == "本轮"
    assert history["finished"] and history == session_todo(root, "alice", "web", "s1", integration_id="previous")


def test_snapshot_is_not_rebased_on_a_concurrent_write_or_a_supplied_version(root):
    policy = configure(root)
    integration = IntegrationStore(CardStore(root, "alice"), "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run", policy)
    cancel = threading.Event()
    create = TodoRequest(todo, 0, True, 0, None, 0)
    ready = threading.Barrier(2)

    def attempt(key):
        ready.wait(timeout=5)
        try:
            return create("create", goal="目标", changes=[add(key)], cancel_event=cancel)["revision"]
        except TodoError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(attempt, ["a", "b"])) == {1, "todo_already_exists"}
    assert todo.tail(20_000)["total"] == 1
    edit = TodoRequest(todo, 1, False, 0, None, 0)
    edit("apply", changes=[add("c")], cancel_event=cancel)
    with pytest.raises(TodoError, match="版本冲突"):
        edit("apply", changes=[add("d")], expected_revision=2, cancel_event=cancel)
    with pytest.raises(TodoError, match="版本冲突"):
        edit("end", reason="旧请求", cancel_event=cancel)
    assert todo.tail(20_000)["total"] == 2 and not todo.end_request()


@pytest.mark.parametrize("legacy", [False, True])
def test_guidance_fence_covers_dequeued_and_committed_but_unseen_input(root, legacy):
    policy = configure(root)
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run", policy)
    cancel = threading.Event()
    if legacy:
        queue = Queue()
        mailbox = QueuedGuidance(queue)
        queue.put("只核对")
    else:
        mailbox = GuidanceMailbox()
        mailbox.offer("只核对")
    queued = TodoRequest(todo, 0, True, 0, mailbox, 0)
    assert len(mailbox.drain()) == 1
    with pytest.raises(TodoError, match="用户已补充引导"):
        queued("create", goal="部署", changes=[add("a")], cancel_event=cancel)
    with store.db(write=True) as db:
        card = store.append("web", "s1", "i", "user_text", {"text": "只核对"}, level="guidance", transaction=db)
        todo.steer(card.seq, transaction=db)
    assert todo.tail(20_000)["revision"] == 0  # No assisted board was materialized.
    with pytest.raises(TodoError, match="用户已补充引导"):
        TodoRequest(todo, 0, True, 0, None, 0)("apply", goal="部署", changes=[add("a")], cancel_event=cancel)
    integration.request_finished(accepted_seq=card.seq)
    fresh = TodoRequest(todo, 0, True, card.seq, mailbox, 1)
    fresh("create", goal="核对", changes=[add("a")], cancel_event=cancel)
    assert todo.tail(20_000)["goal"] == "核对"


def test_empty_creation_correction_never_turns_bad_input_into_a_plan(root):
    policy = configure(root)
    integration = IntegrationStore(CardStore(root, "alice"), "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run", policy)
    cancel = threading.Event()
    create = TodoRequest(todo, 0, True, 0, None, 0)
    for goal, changes in [("", [add("a")]), ("目标", []), ("目标", [add("a"), complete("b")]),
                          ("目标", [add("a"), add("a")])]:
        with pytest.raises(TodoError):
            create("create", goal=goal, changes=changes, expected_revision=5, cancel_event=cancel)
    for invalid in (True, -1, "1", 1.5):
        with pytest.raises(TodoError, match="非负整数"):
            create("create", goal="目标", changes=[add("a")], expected_revision=invalid, cancel_event=cancel)
    assert todo.tail(20_000)["revision"] == 0 and not todo.engaged()
    cancel.set()
    with pytest.raises(TodoError, match="取消"):
        create("create", goal="目标", changes=[add("a")], cancel_event=cancel)
    assert not todo.engaged()


def test_superseded_only_board_is_not_an_empty_creation_slot(root):
    policy = configure(root)
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "i")
    integration.start()
    todo = TodoStore(integration, "run", policy)
    cancel = threading.Event()
    todo.apply("create", goal="旧目标", changes=[add("a")], cancel_event=cancel, expected_revision=0)
    with store.db(write=True) as db:
        card = store.append("web", "s1", "i", "user_text", {"text": "换目标"}, level="guidance", transaction=db)
        todo.steer(card.seq, transaction=db)
    integration.request_finished(accepted_seq=card.seq)
    todo.apply("apply", goal="新目标", expected_revision=2, cancel_event=cancel,
               changes=[{"op": "supersede", "id": "a", "reason": "用户改变目标"}])
    state = todo.tail(20_000)
    assert not state["total"] and not state["can_create"] and state["state"] == "active"
    request = TodoRequest(todo, state["revision"], False, card.seq, None, 0)
    with pytest.raises(TodoError, match="已挂载"):
        request("create", goal="覆盖", changes=[add("b")], cancel_event=cancel)
    request("apply", changes=[add("b")], cancel_event=cancel)
    assert [item["id"] for item in todo.apply("get", cancel_event=cancel)["board"]["items"]] == ["a", "b"]
