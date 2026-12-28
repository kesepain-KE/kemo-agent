"""Session initialization and validated runtime settings for one request."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from run.conversation.runtime_helpers import positive


def restore_context_policy(settings, runtime, capabilities, input_limit, resumed_record, session):
    from run.context import ContextPolicy

    context_policy = ContextPolicy.from_settings(settings, input_limit)
    context_model = [runtime["type"], runtime["model"],
                     capabilities.provider_id if capabilities else "",
                     capabilities.provider_model if capabilities else ""]
    previous_window = (resumed_record or {}).get("context_window")
    if previous_window and previous_window.get("context_policy"):
        context_policy = ContextPolicy.resume(
            previous_window, input_limit=input_limit,
            model_changed=previous_window.get("runtime_model") != context_model,
            recheck=(resumed_record or {}).get("context_recheck"),
        )
    elif session:
        context_policy.restore_session(session, runtime, capabilities, input_limit)
    return context_policy, context_model


def prepare_session_runtime(request, *, root, user, source, session_id, integration_id,
                            resume_id, run_id, bind_owned_stop, provider_factory,
                            tool_registry_factory, cancel_event, usage_total, runtime_state):
    """Create the integration and validated runtime settings for one request."""
    from run.cards import CardMeter, CardStore, IntegrationStore
    from run.config import load_config, tool_argument_retry_limit
    from run.conversation.media_routing import prepare_provider_request
    from run.conversation.request_input import request_content_blocks
    from run.extensions import context_input_budget, model_output_token_limit, resolve_reasoning_selection
    from run.infra import EngineError
    from provider.retry import RetryCancelled, RetryManager
    from run.tools import ToolRuntime, apply_runtime_tool_policy, ToolRegistry
    from run.conversation.todo import TodoPolicy, TodoStore
    compress_only = bool(request.get("compress_only"))
    content_blocks = [] if compress_only else request_content_blocks(request)
    if not resume_id and not compress_only and not content_blocks and not request.get("uploaded_files"):
        raise EngineError("请求必须包含非空 prompt、content[] 或 uploaded_files")
    config = load_config(user, root)
    configured_provider = config.get("provider") or {}
    store = CardStore(root, user, meter=CardMeter.for_model(
        str(configured_provider.get("type") or ""), str(configured_provider.get("model") or "")))
    if store.ensure_session(source, session_id)["meter_key"] != store.meter.key:
        store.remeter(source, session_id)
    root_execution_id = str(request.get("_agent_root_task_id") or "")
    if not root_execution_id and not resume_id:
        root_execution_id = f"main-task-{uuid4().hex}"
        request["_agent_root_task_id"] = root_execution_id
    integration = IntegrationStore(
        store, source, session_id, integration_id, root_execution_id=root_execution_id,
    )
    integration.metered = True
    runtime_state["integration"] = integration
    resumed_record = integration.resume_decisions() if resume_id else None
    session = None
    if resumed_record is None:
        session = integration.start()
        if request.get("_package_reference_snapshots"):
            from store.runtime.references import engine_started
            engine_started(root, user, run_id, integration_id)
    else:
        request.update(resumed_record["decision_checkpoint"])
        if not request.get("_agent_root_task_id"):
            request["_agent_root_task_id"] = integration.root_execution_id or f"main-task-{uuid4().hex}"
        integration.root_execution_id = str(request["_agent_root_task_id"])
        run_id = str(request.get("run_id") or (resumed_record.get("todo_board") or {}).get("run_id") or run_id)
        usage_total.update(resumed_record.get("usage") or {})
        if source == "web" and request.get("_has_package_references"):
            from store.runtime.references import resume
            snapshots = resume(root, user, source, session_id, run_id, integration_id)
            if not snapshots:
                raise EngineError("原运行的能力包快照缺失，未继续执行")
            request["_package_reference_snapshots"] = snapshots
            request["_resumed_package_references"] = run_id
    request["run_id"] = run_id
    tool_runtime = ToolRuntime(integration, cancel_event=cancel_event)
    runtime_state["tool_runtime"] = tool_runtime
    if resume_id:
        tool_runtime.restore_decisions()
        if callable(bind_owned_stop):
            bind_owned_stop(tool_runtime.cancel_decisions)
    if cancel_event.is_set():
        raise RetryCancelled("用户停止了当前整合")
    prepared = prepare_provider_request(
        request, base=root, user=user, source=source, session_id=session_id,
        content_blocks=content_blocks, dependencies=SimpleNamespace(provider_factory=provider_factory),
        cancel_event=cancel_event)
    config, runtime, provider = prepared.config, prepared.runtime_provider, prepared.provider
    from run.cards import MeteredProvider
    provider = MeteredProvider(provider, root, user, integration.usage_scope, live=(integration, usage_total))
    actual_meter = CardMeter.for_model(str(runtime.get("type") or ""), str(runtime.get("model") or ""))
    if store.meter != actual_meter:
        store.meter = actual_meter
    current_session = store.session(source, session_id)
    if current_session is None:
        raise EngineError("当前会话已不存在")
    if current_session["meter_key"] != actual_meter.key:
        store.remeter(source, session_id)
    settings, tool_settings = config.get("agents") or {}, config.get("tools") or {}
    argument_repairs = tool_argument_retry_limit(config)
    output_reserve = positive(settings, "output_reserve", 10000)
    reasoning = resolve_reasoning_selection(config, runtime, provider, cancel_event=cancel_event)
    max_output_tokens = model_output_token_limit(
        reasoning.capabilities,
        configured=(positive(runtime, "max_tokens", output_reserve) if runtime.get("max_tokens") is not None else None))
    capacity = context_input_budget(
        positive(settings, "token_limit", 1000000), reasoning.capabilities,
        output_reserve=min(output_reserve, max_output_tokens) if max_output_tokens else output_reserve,
    )
    ratio = settings.get("token_compression_ratio", .3)
    if isinstance(ratio, bool) or not isinstance(ratio, (float, int)) or not 0 < ratio < 1:
        raise EngineError("agents.token_compression_ratio 必须在 0 和 1 之间")
    retry = RetryManager(max_retries=(config.get("provider_runtime") or {}).get("max_retries", 5))
    if request.get("_auto_retry") is False:
        retry = RetryManager(max_retries=0)
    todo_policy = (TodoPolicy.from_config(config) if not compress_only
                   and source in {"web", "app", "cli"} and not request.get("_task_plan_id") else None)
    todo_enabled = todo_policy is not None and todo_policy.enabled
    registry = (apply_runtime_tool_policy(tool_registry_factory(root, user), config, allow_run_todo=todo_enabled)
                if tool_settings.get("enabled", True) else ToolRegistry({}))
    todo = (TodoStore(integration, run_id, todo_policy)
            if todo_enabled and todo_policy is not None and "todo" in registry.tools else None)
    if (todo_policy and todo_policy.enabled and todo_policy.mode == "strict"
            and (todo is None or not any(
                tool.enabled and (tool.name in {"shell", "exec"}
                or tool.plugin == "shell"
                )
                for tool in registry.tools.values()
            ))):
        raise EngineError("严格 Todo 需要当前主对话获准使用 todo 和 shell 工具")
    return SimpleNamespace(
        run_id=run_id, compress_only=compress_only, content_blocks=content_blocks, session_state=session,
        config=config, runtime=runtime, provider=provider,
        store=store, integration=integration, tool_runtime=tool_runtime, resumed_record=resumed_record,
        settings=settings, tool_settings=tool_settings, argument_repairs=argument_repairs, output_reserve=capacity["output_reserve"],
        reasoning=reasoning, max_output_tokens=max_output_tokens, capacity=capacity, input_limit=capacity["effective_token_limit"],
        ratio=ratio, retry=retry, todo_policy=todo_policy, todo=todo, registry=registry, prepared=prepared,
    )
