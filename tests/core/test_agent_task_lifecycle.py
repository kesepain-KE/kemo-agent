from __future__ import annotations

import json
import shutil
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from types import SimpleNamespace

import pytest

from plugins.task_time.tool import run as task_time
from provider.protocol.models import ToolCallItem, ToolResultItem
from provider.schema import ChatResponse, ToolCall
from run.agents import AgentRunResult, AgentScheduler, AgentTimeoutError
from run.agents import TaskCoordinator, TaskLedger, safe
from run.cards import CardStore
from run.conversation import GuidanceMailbox
from run.engine import iter_request_events
from run.scheduler import CronStore
from run.tasks import PlanStore, normalize_plan
from tests.media_input_support import PROJECT, MediaProvider, make_root

SCHEDULERS = {}
JOBS = {}


def eventually(predicate, timeout=15, *, diagnostic=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    assert predicate(), diagnostic() if diagnostic is not None else None


@pytest.fixture
def setup(tmp_path, monkeypatch):
    make_root(tmp_path)
    directory = tmp_path / 'plugins/subagent_dispatch'
    directory.mkdir()
    manifest = {'name': 'subagent_dispatch', 'description': 'test scoped dispatch',
                'input_schema': {'type': 'object', 'properties': {
                    'action': {'type': 'string'}, 'agent': {'type': 'string'}, 'wait': {'type': 'boolean'},
                    'input': {'type': 'object'}},
                    'required': ['action', 'agent'], 'additionalProperties': False},
                'entrypoint': 'tool.py:run', 'version': '1.0.0', 'enabled': True, 'execution_mode': 'thread'}
    (directory / 'SKILL.md').write_text('# subagent_dispatch\nTest\n\n', 'utf-8')
    (directory / 'plugin.yaml').write_text(json.dumps(manifest), 'utf-8')
    (directory / 'tool.py').write_text('''from tests.core.test_agent_task_lifecycle import SCHEDULERS, JOBS

def run(action, agent, wait=False, input=None, *, context):
    scheduler = SCHEDULERS[context['root']]
    task_id = scheduler.submit_callable(agent, input or {}, JOBS[agent], source=context['source'],
        session_id=context['session_id'], ownership=context['task_ownership_factory']())
    if wait:
        value = scheduler.wait(task_id, timeout=3, source=context['source'], session_id=context['session_id'])
        return {'ok': True, 'status': 'completed', 'task_id': task_id, 'data': value}
    return {'ok': True, 'status': 'queued', 'task_id': task_id, 'detached': True}
''', 'utf-8')
    scheduler = AgentScheduler(SimpleNamespace(root=tmp_path, user='alice', config={}))
    SCHEDULERS[str(tmp_path)] = scheduler
    monkeypatch.setattr('run.agents.get_agent_scheduler', lambda *a, **k: scheduler)
    yield tmp_path, scheduler
    scheduler.close(wait=True, cancel_pending=True)
    SCHEDULERS.pop(str(tmp_path), None)
    JOBS.clear()


def launch(root, *, agents=('worker',), wait=False, provider=None, mailbox=None):
    provider = provider or MediaProvider([
        ChatResponse(text='', tool_calls=[ToolCall(id=f'call_{i}', name='subagent_dispatch',
            arguments={'action': 'call', 'agent': agent, 'wait': wait}) for i, agent in enumerate(agents)]),
        ChatResponse(text='draft response'), ChatResponse(text='merged final'),
    ])
    cancel = threading.Event()
    events, errors = [], []
    def run():
        try:
            events.extend(iter_request_events({'user': 'alice', 'source': 'web', 'session_id': 'scope',
                          'run_id': 'run_test', 'prompt': 'perform task', '_guidance_queue': mailbox}, root=root,
                          provider_factory=lambda _: provider, cancel_event=cancel))
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, cancel, events, errors, provider


def root_record(root):
    records, _ = TaskLedger(root, 'alice').records('web', 'scope', parent='')
    return records[0] if records else {}


@pytest.fixture
def timer_setup(setup):
    root, _ = setup
    shutil.copytree(PROJECT / 'plugins/task_time', root / 'plugins/task_time')
    return setup


def time_parse(action):
    return ToolCall(id='time_parser', name='subagent_dispatch', arguments={
        'action': 'call', 'agent': 'time_plan', 'input': {'action': action},
    })


def time_write(call_id, *, title, task_id=None):
    arguments = {'title': title, 'type': 'daily', 'time': '09:30', 'prompt': 'send a reminder',
                 'action': 'update' if task_id else 'create'}
    if task_id:
        arguments['task_id'] = task_id
    return ToolCall(id=call_id, name='task_time', arguments=arguments)


def time_results(root):
    return [card.raw_payload for card in CardStore(root, 'alice').raw_page('web', 'scope', limit=100)
            if card.raw_kind == 'tool_result' and card.raw_payload['original_call']['name'] == 'task_time'
            and not card.raw_payload['execution']['execution_live']]


@pytest.mark.parametrize('action', ['create', 'edit'])
@pytest.mark.parametrize('write_first', [True, False])
def test_time_plan_blocks_both_batch_orders_until_the_draft_reaches_the_model(timer_setup, action, write_first):
    root, _ = timer_setup
    cron = CronStore(root, 'alice')
    task_id = None
    if action == 'edit':
        task_id = task_time('create', title='untouched', prompt='original', type='daily', time='07:00',
                            context={'root': str(root), 'user': 'alice', 'source': 'test'})['task']['task_id']
    original = cron.list_tasks()
    release = threading.Event()
    draft = {'action': action, 'title': 'verified-draft', 'type': 'daily', 'time': '09:30',
             'prompt': 'send a reminder'}
    JOBS['time_plan'] = lambda cancel: release.wait(10) and draft
    early = time_write('early', title='guessed-time', task_id=task_id)
    parser = time_parse(action)
    provider = MediaProvider([
        ChatResponse(text='', tool_calls=[early, parser] if write_first else [parser, early]),
        ChatResponse(text='', tool_calls=[time_write('after_draft', title=draft['title'], task_id=task_id)]),
        ChatResponse(text='done'),
    ])
    thread, _, events, errors, _ = launch(root, provider=provider)
    try:
        eventually(lambda: root_record(root).get('status') == 'waiting_children' and bool(time_results(root)))
        assert len(provider.requests) == 1
        assert cron.list_tasks() == original
        early_result, = time_results(root)
        assert early_result['execution']['status'] == 'not_executed'
        assert early_result['result']['error']['code'] == 'time_plan_required'
    finally:
        release.set()
        thread.join(12)
    assert not thread.is_alive() and not errors
    assert events[-1].type == 'done' and events[-1].metadata['status'] == 'completed', events[-1].to_dict()
    assert len(provider.requests) == 3 and draft['title'] in provider.requests[1].model_dump_json()
    task, = cron.list_tasks()
    assert task['title'] == draft['title'] and task['time'] == draft['time']
    assert task_id is None or task['task_id'] == task_id
    assert [r['execution']['status'] for r in time_results(root)] == ['not_executed', 'completed']
    assert [e.arguments['title'] for e in events
            if e.type == 'tool_call_start' and e.tool_name == 'task_time'] == [draft['title']]


@pytest.mark.parametrize('outcome', ['failed', 'cancelled', 'skip'])
def test_time_plan_without_a_draft_cannot_authorize_a_later_write(timer_setup, outcome):
    root, scheduler = timer_setup
    release = threading.Event()

    def parse(cancel):
        assert release.wait(10)
        if outcome == 'failed':
            raise ValueError('parser rejected the input')
        return {'action': 'skip', 'message': 'no usable time'}

    JOBS['time_plan'] = parse
    provider = MediaProvider([
        ChatResponse(text='', tool_calls=[time_parse('create')]),
        ChatResponse(text='', tool_calls=[time_write('guess_again', title='guessed-time')]),
        ChatResponse(text='no draft'),
    ])
    thread, _, events, errors, _ = launch(root, provider=provider)
    try:
        eventually(lambda: root_record(root).get('status') == 'waiting_children')
        assert len(provider.requests) == 1
        if outcome == 'cancelled':
            child, = TaskLedger(root, 'alice').records(parent=root_record(root)['id'])[0]
            scheduler.cancel(child['id'], source='web', session_id='scope')
    finally:
        release.set()
        thread.join(12)
    assert not thread.is_alive() and not errors
    assert events[-1].type == 'done' and events[-1].metadata['status'] == 'completed', events[-1].to_dict()
    child, = TaskLedger(root, 'alice').records(parent=root_record(root)['id'])[0]
    assert child['status'] == ('completed' if outcome == 'skip' else outcome) and child['handled']
    result, = time_results(root)
    assert result['execution']['status'] == 'not_executed'
    assert result['result']['error']['code'] == 'time_plan_required'
    assert CronStore(root, 'alice').list_tasks() == []


def test_guidance_request_cannot_use_a_time_draft_that_arrives_in_flight(timer_setup):
    root, _ = timer_setup
    release, return_response = threading.Event(), threading.Event()
    draft = {'action': 'create', 'title': 'late-draft', 'type': 'daily', 'time': '09:30',
             'prompt': 'send a reminder'}
    JOBS['time_plan'] = lambda cancel: release.wait(10) and draft

    class Provider(MediaProvider):
        def create(self, request):
            result = super().create(request)
            if len(self.requests) == 2:
                assert return_response.wait(10)
            return result

    provider = Provider([
        ChatResponse(text='', tool_calls=[time_parse('create')]),
        ChatResponse(text='', tool_calls=[time_write('during_guidance', title='guessed-time')]),
        ChatResponse(text='', tool_calls=[time_write('after_draft', title=draft['title'])]),
        ChatResponse(text='done'),
    ])
    mailbox = GuidanceMailbox()
    thread, _, events, errors, _ = launch(root, provider=provider, mailbox=mailbox)
    try:
        eventually(lambda: root_record(root).get('status') == 'waiting_children')
        assert mailbox.offer('keep the message short')[0]
        eventually(lambda: len(provider.requests) == 2)
        request = provider.requests[1].model_dump_json()
        assert 'keep the message short' in request and draft['title'] not in request
        release.set()
        ledger = TaskLedger(root, 'alice')
        eventually(lambda: any(child.get('card_result_seq') for child in
                   ledger.records(parent=root_record(root)['id'])[0]))
        assert CronStore(root, 'alice').list_tasks() == []
    finally:
        release.set()
        return_response.set()
        thread.join(12)
    assert not thread.is_alive() and not errors
    assert events[-1].type == 'done' and events[-1].metadata['status'] == 'completed', events[-1].to_dict()
    assert len(provider.requests) == 4 and draft['title'] in provider.requests[2].model_dump_json()
    assert [r['execution']['status'] for r in time_results(root)] == ['not_executed', 'completed']
    assert [e.arguments['title'] for e in events
            if e.type == 'tool_call_start' and e.tool_name == 'task_time'] == [draft['title']]
    assert [item['title'] for item in CronStore(root, 'alice').list_tasks()] == [draft['title']]


def test_task_plan_boundary_does_not_wait_for_a_time_draft(setup):
    root, _ = setup
    parsing, parser_stopped = threading.Event(), threading.Event()

    def parse(cancel):
        parsing.set()
        if cancel.wait(30):
            parser_stopped.set()
        return {'action': 'skip'}

    def plan(cancel):
        assert parsing.wait(10)
        return AgentRunResult(
            'task_plan', {'action': 'create'}, '', {}, 'fixture',
            metadata={'plan': {'plan_id': 'plan_ready', 'status': 'pending', 'auto_accept': False, 'revision': 1}},
        )

    JOBS.update(time_plan=parse, task_plan=plan)
    provider = MediaProvider([ChatResponse(text='', tool_calls=[
        time_parse('create'),
        ToolCall(id='plan', name='subagent_dispatch',
                 arguments={'action': 'call', 'agent': 'task_plan', 'input': {'action': 'create'}}),
    ])])
    thread, cancel, events, errors, _ = launch(root, provider=provider)
    try:
        assert parser_stopped.wait(12)
    finally:
        if not parser_stopped.is_set():
            cancel.set()
        thread.join(12)
    assert not thread.is_alive() and not errors
    assert len(provider.requests) == 1
    terminal = events[-1]
    assert terminal.type == 'done' and terminal.metadata['status'] == 'limited', terminal.to_dict()
    assert terminal.metadata['requested_stop_reason'] == 'task_plan_approval_required'
    assert terminal.metadata['plan_id'] == 'plan_ready'

@pytest.mark.parametrize("mode", ["default", "enabled", "stopped"])
def test_web_plan_wait_has_a_durable_timeout_only_by_user_opt_in(setup, mode):
    root, _ = setup
    path = root / "users/alice/user_config.yaml"
    config = json.loads(path.read_text("utf-8"))
    if mode == "default":
        global_path = root / "config/global_config.yaml"
        global_config = json.loads(global_path.read_text("utf-8"))
        global_config["task_plan"] = {"auto_accept_on_timeout": True}
        global_path.write_text(json.dumps(global_config), "utf-8")
    else:
        config["task_plan"] = {"auto_accept_on_timeout": True}
        path.write_text(json.dumps(config), "utf-8")
    store = PlanStore(root, "alice")
    plan = store.create(normalize_plan(title="等待审批", description="验证超时规则",
        user="alice", source="web", session_id="scope", steps=[
            {"step_id": "step_1", "title": "执行", "description": "已授权的步骤"},
        ]))
    JOBS["task_plan"] = lambda cancel: AgentRunResult(
        "task_plan", {"action": "create"}, "", {}, "fixture", metadata={"plan": plan},
    )
    provider = MediaProvider([ChatResponse(text="", tool_calls=[
        ToolCall(id="plan", name="subagent_dispatch",
                 arguments={"action": "call", "agent": "task_plan", "input": {"action": "create"}}),
    ])])
    cancel, stop_callbacks = threading.Event(), []
    with closing(iter_request_events(
        {"user": "alice", "source": "web", "session_id": "scope", "run_id": "run_test",
         "prompt": "制定计划", "_bind_owned_stop": stop_callbacks.append},
        root=root, provider_factory=lambda _: provider, cancel_event=cancel,
    )) as events:
        terminal = next(event for event in events if event.type == "done")
        assert terminal.metadata["awaiting_user_approval"] is True
        stored = store.read(plan["plan_id"])
        assert stored["status"] == "pending"
        assert ("approval_deadline" in stored) == (mode != "default")
        if mode == "stopped":
            cancel.set()
            stop_callbacks[-1]()
            assert "approval_deadline" not in store.read(plan["plan_id"])


def test_background_final_is_blocked_then_result_resumes_with_paired_tools(setup):
    root, _ = setup
    config_path = root / "config/global_config.yaml"
    config = json.loads(config_path.read_text("utf-8"))
    config["agent_runtime"] = {"default_timeout": .1}
    config_path.write_text(json.dumps(config), "utf-8")
    release = threading.Event()
    JOBS['worker'] = lambda cancel: release.wait(30) and {'answer': 'child-result'}
    thread, _, events, errors, provider = launch(root)
    try:
        eventually(lambda: (root_record(root) or {}).get('status') == 'waiting_children')
        thread.join(1.25)
        assert thread.is_alive()
        # A slow dispatch can publish an in-flight receipt before its queued result.
        assert 2 <= len(provider.requests) <= 3
        assert not any(e.type == 'done' for e in events)
    finally:
        release.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert 3 <= len(provider.requests) <= 4
    serialized = provider.requests[-1].model_dump_json()
    assert 'child-result' in serialized
    calls = [i.call_id for i in provider.requests[-1].input if isinstance(i, ToolCallItem)]
    results = [i.call_id for i in provider.requests[-1].input if isinstance(i, ToolResultItem)]
    assert calls == results
    assert root_record(root)['status'] == 'completed'
    children, _ = TaskLedger(root, 'alice').records(parent=root_record(root)['id'])
    assert children[0]['handled'] is True


def test_multiple_success_and_failure_results_are_delivered_once(setup):
    root, _ = setup
    release = threading.Event()
    JOBS['one'] = lambda cancel: release.wait(30) and {'answer': 'one-output'}
    def fail(cancel):
        raise ValueError('child failed')
    JOBS['two'] = fail
    thread, _, _, errors, provider = launch(root, agents=('one', 'two'))
    try:
        eventually(lambda: (root_record(root) or {}).get('status') == 'waiting_children')
    finally:
        release.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert 3 <= len(provider.requests) <= 4  # Each result may wake the sole parent independently.
    assert 'one-output' in provider.requests[-1].model_dump_json()
    assert 'child failed' in provider.requests[-1].model_dump_json()
    ledger = TaskLedger(root, 'alice')
    children, _ = ledger.records(parent=root_record(root)['id'])
    assert len(children) == 2 and all(c['handled'] for c in children)


def test_slow_dispatch_receipt_does_not_force_extra_parent_request(setup, monkeypatch):
    root, _ = setup
    release_submit = threading.Event()
    release_two = threading.Event()
    release_one = threading.Event()
    executed, submitted = [], []

    JOBS['one'] = lambda cancel: (
        executed.append('one'), release_one.wait(30) and {'answer': 'one-output'}
    )[1]

    def fail(cancel):
        executed.append('two')
        assert release_two.wait(30)
        raise ValueError('child failed')

    JOBS['two'] = fail
    original_submit = AgentScheduler.submit_callable

    def submit_callable(self, agent, input_data, job, *args, **kwargs):
        assert release_submit.wait(30)
        value = original_submit(self, agent, input_data, job, *args, **kwargs)
        submitted.append(agent)
        return value

    monkeypatch.setattr(AgentScheduler, 'submit_callable', submit_callable)

    def live_tools():
        with CardStore(root, 'alice').db() as db:
            return db.execute(
                'SELECT count(*) FROM card_tool_executions WHERE execution_live=1'
            ).fetchone()[0]

    class Provider(MediaProvider):
        def create(self, request):
            result = super().create(request)
            count = len(self.requests)
            if count == 2:
                release_submit.set()
                eventually(lambda: len(submitted) == 2 and live_tools() == 0, timeout=5)
            elif count == 3:
                release_two.set()
            return result

    provider = Provider([
        ChatResponse(text='', tool_calls=[
            ToolCall(id='call_one', name='subagent_dispatch',
                     arguments={'action': 'call', 'agent': 'one', 'wait': False}),
            ToolCall(id='call_two', name='subagent_dispatch',
                     arguments={'action': 'call', 'agent': 'two', 'wait': False}),
        ]),
        ChatResponse(text='draft response'),
        ChatResponse(text='merged final'),
    ])
    thread, _, _, errors, _ = launch(root, provider=provider)
    try:
        eventually(lambda: root_record(root).get('status') == 'waiting_children')
    finally:
        release_submit.set()
        release_two.set()
        release_one.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert 3 <= len(provider.requests) <= 4
    assert 'one-output' in provider.requests[-1].model_dump_json()
    assert 'child failed' in provider.requests[-1].model_dump_json()
    assert sorted(executed) == ['one', 'two']
    children, _ = TaskLedger(root, 'alice').records(parent=root_record(root)['id'])
    assert len(children) == 2 and all(child['handled'] for child in children)
    assert root_record(root)['status'] == 'completed'


def test_ordinary_tool_result_still_wakes_parent_while_child_runs(timer_setup):
    root, _ = timer_setup
    release = threading.Event()
    ordinary_processed = threading.Event()
    JOBS['worker'] = lambda cancel: release.wait(30) and {'answer': 'child-result'}

    class Provider(MediaProvider):
        def create(self, request):
            result = super().create(request)
            if len(self.requests) == 3:
                ordinary_processed.set()
            return result

    provider = Provider([
        ChatResponse(text='', tool_calls=[ToolCall(
            id='call_dispatch', name='subagent_dispatch',
            arguments={'action': 'call', 'agent': 'worker', 'wait': False},
        )]),
        ChatResponse(text='', tool_calls=[ToolCall(
            id='call_time', name='task_time', arguments={'action': 'list'},
        )]),
        ChatResponse(text='after ordinary tool'),
        ChatResponse(text='final'),
    ])
    thread, _, _, errors, _ = launch(root, provider=provider)
    try:
        assert ordinary_processed.wait(5)
        assert thread.is_alive()
    finally:
        release.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert 'task_time' in provider.requests[2].model_dump_json()
    assert root_record(root)['status'] == 'completed'
    children, _ = TaskLedger(root, 'alice').records(parent=root_record(root)['id'])
    assert len(children) == 1 and children[0]['handled']


def test_sync_result_does_not_create_a_duplicate_notification(setup, monkeypatch):
    root, _ = setup
    waiting = threading.Event()
    wait = TaskCoordinator.wait

    def observe_wait(coordinator, *args, **kwargs):
        waiting.set()
        return wait(coordinator, *args, **kwargs)

    def work(cancel):
        assert waiting.wait(3)
        return {'answer': 'sync-output'}

    # Keep the synchronous dispatch live through the initial receipt grace.
    monkeypatch.setattr(TaskCoordinator, 'wait', observe_wait)
    JOBS['worker'] = work
    thread, _, _, errors, provider = launch(root, wait=True)
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert len(provider.requests) == 2
    assert root_record(root)['status'] == 'completed'


def test_sync_child_failure_allows_replacement_while_parent_waits(setup, monkeypatch):
    root, _ = setup
    registrations = []
    original = TaskLedger.register

    def register(ledger, task, ownership):
        if registrations:
            # Preparation runs in the tool worker. The main loop can already
            # be waiting for this very dispatch when the child is registered.
            eventually(lambda: root_record(root).get('status') == 'waiting_children', timeout=3)
        registrations.append(root_record(root)['status'])
        return original(ledger, task, ownership)

    monkeypatch.setattr(TaskLedger, 'register', register)

    def fail(cancel):
        raise ValueError('first child input rejected')

    JOBS['bad'] = fail
    JOBS['corrected'] = lambda cancel: {'answer': 'replacement-output'}
    provider = MediaProvider([
        ChatResponse(text='', tool_calls=[ToolCall(id=f'call_{agent}', name='subagent_dispatch',
            arguments={'action': 'call', 'agent': agent, 'wait': True})])
        for agent in ('bad', 'corrected')
    ] + [ChatResponse(text='replacement final')])
    thread, _, _, errors, _ = launch(root, provider=provider)
    thread.join(10)
    assert not thread.is_alive() and not errors
    assert registrations[-1] == 'waiting_children'
    assert 'replacement-output' in provider.requests[-1].model_dump_json()
    ledger = TaskLedger(root, 'alice')
    children, _ = ledger.records('web', 'scope', parent=root_record(root)['id'])
    assert [child['status'] for child in children] == ['failed', 'completed']
    assert all(child['handled'] for child in children)
    assert root_record(root)['status'] == 'completed'


@pytest.mark.parametrize('status', ['running', 'merging', 'waiting_children'])
def test_open_parent_accepts_children_in_each_execution_phase(tmp_path, status):
    from run.agents.queue import AgentTask

    (tmp_path / 'users/alice').mkdir(parents=True)
    coordinator = TaskCoordinator(tmp_path, 'alice', 'web', 'scope', 'run', {})
    owner = coordinator.ownership('call')
    coordinator.ledger.update(coordinator.id, status=status)
    child = AgentTask('child', 'worker', {}, source='web', session_id='scope')
    coordinator.ledger.register(child, owner)
    assert coordinator.ledger.get(child.id, 'web', 'scope')['root_task_id'] == coordinator.id
    from run.agents.controls import _owned_record
    with coordinator.ledger.db() as db:
        record = _owned_record(coordinator.ledger, db, child.id, 'web', 'scope', owner, active=True)
    assert record['id'] == child.id


@pytest.mark.parametrize('status', [
    'finalizing', 'cancelling', 'completed', 'limited', 'partial',
    'failed', 'cancelled', 'interrupted', 'timed_out', 'tool_limit',
])
def test_closing_or_closed_parent_rejects_children(tmp_path, status):
    from run.agents.queue import AgentTask

    (tmp_path / 'users/alice').mkdir(parents=True)
    coordinator = TaskCoordinator(tmp_path, 'alice', 'web', 'scope', 'run', {})
    owner = coordinator.ownership('call')
    coordinator.ledger.update(coordinator.id, status=status)
    child = AgentTask('late-child', 'worker', {}, source='web', session_id='scope')
    with pytest.raises(ValueError, match='主任务已收束或子任务归属无效'):
        coordinator.ledger.register(child, owner)
    assert coordinator.children() == []


@pytest.mark.parametrize('mismatch', ['source', 'session_id', 'attempt_id'])
def test_waiting_parent_still_rejects_wrong_ownership(tmp_path, mismatch):
    from run.agents.queue import AgentTask

    (tmp_path / 'users/alice').mkdir(parents=True)
    coordinator = TaskCoordinator(tmp_path, 'alice', 'web', 'scope', 'run', {})
    owner = coordinator.ownership('call')
    coordinator.ledger.update(coordinator.id, status='waiting_children')
    fields = {'source': 'web', 'session_id': 'scope'}
    if mismatch == 'attempt_id':
        owner['attempt_id'] = 'stale-attempt'
    else:
        fields[mismatch] = 'other'
    child = AgentTask('wrong-child', 'worker', {},
                      source=fields['source'], session_id=fields['session_id'])
    with pytest.raises(ValueError, match='主任务已收束或子任务归属无效'):
        coordinator.ledger.register(child, owner)
    assert coordinator.children() == []


def test_cancel_waits_for_real_exit_and_never_resumes_provider(setup):
    root, _ = setup
    release = threading.Event()
    JOBS['worker'] = lambda cancel: release.wait(30) and {'answer': 'late'}
    thread, cancel, _, errors, provider = launch(root)
    eventually(lambda: (root_record(root) or {}).get('status') == 'waiting_children')
    cancel.set()
    try:
        eventually(lambda: (root_record(root) or {}).get('status') == 'cancelling')
        eventually(lambda: TaskLedger(root, 'alice').records(
            'web', 'scope', parent=root_record(root)['id'])[0][0]['status'] == 'cancelling')
        stopped_requests = len(provider.requests)
        assert 2 <= stopped_requests <= 3
        time.sleep(.1)
        assert thread.is_alive() and len(provider.requests) == stopped_requests
    finally:
        release.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert root_record(root)['status'] == 'cancelled'
    assert len(provider.requests) == stopped_requests


def test_timed_out_running_is_not_an_execution_terminal(setup):
    root, _ = setup
    future = Future()
    def detached(cancel):
        raise AgentTimeoutError('still running', process_terminated=False, completion_future=future)
    JOBS['worker'] = detached
    thread, _, events, errors, provider = launch(root)
    try:
        eventually(
            lambda: (root_record(root) or {}).get('status') == 'waiting_children',
            diagnostic=lambda: {
                'root': root_record(root), 'thread_alive': thread.is_alive(),
                'events': [event.to_dict() for event in events[-5:]],
                'errors': [repr(error) for error in errors], 'requests': len(provider.requests),
            },
        )
        time.sleep(.1)
        assert thread.is_alive() and 2 <= len(provider.requests) <= 3
    finally:
        future.set_result({'answer': 'late-output'})
        thread.join(8)
    assert not thread.is_alive() and not errors
    assert 'late-output' in provider.requests[-1].model_dump_json()
    assert root_record(root)['status'] == 'completed'


def test_guidance_wakes_the_same_parent_before_child_exits(setup):
    root, _ = setup
    mailbox = GuidanceMailbox()
    release = threading.Event()
    JOBS['worker'] = lambda cancel: release.wait(30) and {'answer': 'child-output'}
    thread, _, events, errors, provider = launch(root, mailbox=mailbox)
    try:
        eventually(
            lambda: (root_record(root) or {}).get('status') == 'waiting_children',
            diagnostic=lambda: {
                'root': root_record(root), 'thread_alive': thread.is_alive(),
                'events': [event.to_dict() for event in events[-5:]],
                'errors': [repr(error) for error in errors], 'requests': len(provider.requests),
            },
        )
        assert mailbox.offer('change the delivery format')[0]
        eventually(lambda: any(
            'change the delivery format' in value.model_dump_json() for value in provider.requests
        ))
        assert thread.is_alive()
    finally:
        release.set()
    thread.join(8)
    assert not thread.is_alive() and not errors
    assert 4 <= len(provider.requests) <= 5


def test_fast_scheduler_cannot_overwrite_completed_with_a_slow_queued_snapshot(setup):
    root, scheduler = setup
    coordinator = TaskCoordinator(root, 'alice', 'web', 'fast', 'run', {'prompt': 'fast'})
    for index in range(24):
        task_id = scheduler.submit_callable('worker', {}, lambda cancel: {'answer': 'ok'},
            source='web', session_id='fast', ownership=coordinator.ownership(str(index)))
        # Completion includes durable ledger writes on hosted Windows runners.
        scheduler.wait(task_id, timeout=15, source='web', session_id='fast')
        record = coordinator.ledger.get(task_id, 'web', 'fast')
        assert record['status'] == 'completed' and not record['execution_live']
        coordinator.acknowledge_sync(task_id)
    coordinator.acknowledge()
    coordinator.finish('completed')


def test_sync_delivery_waits_for_provider_acceptance_and_retries_without_reexecution(setup):
    root, scheduler = setup
    coordinator = TaskCoordinator(root, 'alice', 'web', 'sync', 'run', {'prompt': 'sync'})
    executions = []
    task_id = scheduler.submit_callable('worker', {}, lambda cancel: executions.append(1) or {'answer': 'ok'},
        source='web', session_id='sync', ownership=coordinator.ownership('sync-call'))
    scheduler.wait(task_id, timeout=15, source='web', session_id='sync')
    coordinator.acknowledge_sync(task_id)
    assert coordinator.ledger.get(task_id, 'web', 'sync')['handled'] is False
    assert coordinator.notifications() is None  # Already present in the paired tool message.
    with pytest.raises(RuntimeError):
        coordinator.finish('completed')
    retry = TaskCoordinator(root, 'alice', 'web', 'sync', 'retry', {'_agent_root_task_id': coordinator.id})
    assert retry.notifications() is not None
    retry.acknowledge()
    retry.finish('completed')
    assert executions == [1]


def test_task_polling_does_not_rewrite_unchanged_records(tmp_path, monkeypatch):
    (tmp_path / 'users/alice').mkdir(parents=True)
    coordinator = TaskCoordinator(tmp_path, 'alice', 'web', 'poll', 'run', {'prompt': 'poll'})
    coordinator.ownership('call')
    writes = []
    original = TaskLedger.put
    def observe(db, record):
        writes.append(record['id'])
        original(db, record)
    monkeypatch.setattr(TaskLedger, 'put', staticmethod(observe))
    for _ in range(3):
        assert coordinator.ledger.get(coordinator.id, 'web', 'poll')
        assert coordinator.ledger.records('web', 'poll')[1] == 1
    assert writes == []


def test_scope_sealing_recovery_and_redaction(tmp_path):
    (tmp_path / 'users/alice').mkdir(parents=True)
    (tmp_path / 'users/bob').mkdir(parents=True)
    coordinator = TaskCoordinator(tmp_path, 'alice', 'web', 'scope', 'run', {'prompt': 'safe'})
    owner = coordinator.ownership('call')
    from run.agents.queue import AgentTask
    child = AgentTask('agent-task-' + 'a' * 32, 'worker', {}, source='web', session_id='scope')
    ledger = coordinator.ledger
    ledger.register(child, owner)
    assert ledger.get(child.id, 'web', 'other') is None
    assert TaskLedger(tmp_path, 'bob').path != ledger.path
    with pytest.raises(RuntimeError):
        coordinator.finish('completed')
    ledger.update(child.id, status='completed', execution_live=False, result={'answer': 1})
    notification = coordinator.notifications()
    assert notification and not coordinator.notifications()
    # New executor attempt redelivers only results whose provider response was not accepted.
    restarted = TaskCoordinator(tmp_path, 'alice', 'web', 'scope', 'run', {'_agent_root_task_id': coordinator.id})
    restarted.ownership('call2')
    assert restarted.notifications()
    restarted.acknowledge()
    restarted.finish('completed')
    with pytest.raises(ValueError):
        ledger.register(AgentTask('late', 'worker', {}, source='web', session_id='scope'), owner)
    ledger.update(child.id, status='running', owner='old-owner', pid=0, process_started=0, execution_live=True)
    assert ledger.get(child.id, 'web', 'scope')['status'] == 'running'
    assert ledger.get(child.id, 'web', 'scope')['execution_live'] is True
    assert ledger.get(child.id, 'web', 'scope')['reconcile_unverified'] is True
    public = safe({'reasoning': 'private', 'password': 'password-value', 'metadata': {'raw': 'unsafe'},
                   'answer': 'Bearer abcdefghijklmnopqrstuvwxyz12345', 'huge': 'x' * 50000})
    assert 'private' not in str(public) and 'password-value' not in str(public) and 'unsafe' not in str(public)
    assert len(json.dumps(public)) < 17000
