"""CardStream context inspection. Reading status never creates a history store."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from run.cards import (
    CardMeter, CardStore, DynamicTail, RequestOccupancy, card_read_connection,
    compression_history_budget, estimate_request_tokens,
    estimate_tokens, json_text, protocol_items, session_key,
)
from run.config import (
    ConfigError, DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS, build_prompt_bundle, load_config, project_root,
    provider_runtime_config, read_dynamic_tail,
)
from run.conversation import required_text
from run.context.policy import ContextPolicy
from run.tools import ToolRegistry, apply_runtime_tool_policy, discover_tools
from run.extensions import cached_model_capabilities, context_input_budget, model_output_token_limit


def context_status(request: dict[str, Any], *, root: Path | None = None,
                   tool_registry_factory=discover_tools, prompt_bundle=None,
                   tool_registry=None) -> dict[str, Any]:
    user, source, session_id = (required_text(request, key) for key in ("user", "source", "session_id"))
    base = (root or project_root()).resolve()
    config = load_config(user, base)
    agents = config.get("agents") or {}
    if not (config.get("tools") or {}).get("enabled", True):
        registry = ToolRegistry({})
    elif tool_registry is None:
        registry = apply_runtime_tool_policy(tool_registry_factory(base, user), config)
    else:
        # 已选注册表保留调用方的 Todo 选择，同时按当前策略限制 Schema 与提示。
        registry = apply_runtime_tool_policy(tool_registry, config, allow_run_todo=True)
    bundle = prompt_bundle or build_prompt_bundle(
        base, user, config, tool_registry=registry,
        source=source, session_id=session_id)
    provider = config.get("provider") or {}
    store = CardStore(base, user, meter=CardMeter.for_model(
        str(provider.get("type") or ""), str(provider.get("model") or "")))
    state = store.session(source, session_id) if store.path.is_file() else None
    live_window = None
    if state and state["lifecycle"] == "open":
        with card_read_connection(base, user) as db:
            row = db.execute(
                "SELECT json_extract(record_json, '$.context_window') FROM card_integrations "
                "WHERE session_key=? AND generation=? AND response_closed=0",
                (session_key(source, session_id), state["generation"]),
            ).fetchone() if db is not None else None
            if row and row[0]:
                live_window = json.loads(row[0])
    dynamic = read_dynamic_tail(base, user, config, source=source, session_id=session_id)
    tail_items = DynamicTail(json_text(dynamic)).items()
    output_reserve = int(agents.get("output_reserve", 10000))
    configured = int(agents.get("token_limit", 1000000))
    try:
        runtime = provider_runtime_config(config)
        capabilities = cached_model_capabilities(runtime)
    except ConfigError:
        runtime = provider
        capabilities = None  # Status remains readable before API credentials exist.
    max_output_tokens = model_output_token_limit(
        capabilities, configured=provider.get("max_tokens"),
    )
    capacity = context_input_budget(
        configured, capabilities,
        output_reserve=min(output_reserve, max_output_tokens) if max_output_tokens else output_reserve,
    )
    limit = capacity["effective_token_limit"]
    soft_limit = agents.get("max_active_context_tokens", DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS)
    policy = ContextPolicy.from_settings(agents, limit)
    inherited = live_window is None and policy.restore_session(state, runtime, capabilities, limit)
    threshold = policy.threshold
    compression_ratio = agents.get("token_compression_ratio", .3)
    tools = [tool.model_dump(mode="json", exclude_none=True) for tool in registry.protocol_tools()]
    needs_wire = live_window is None and max_output_tokens is not None and capacity["context_window_source"] == "model"
    snapshot = store.snapshot(source, session_id) if state and needs_wire else None
    if snapshot:
        summary = next((card for card in snapshot.cards if card.view_kind == "summary"), None)
        metrics = {"history_tokens": snapshot.history_tokens, "cards_active": len(snapshot.cards),
                   "last_seq": snapshot.last_seq, "view_epoch": snapshot.view_epoch,
                   "summary": {"exists": summary is not None, "card_id": summary.card_id if summary else None,
                               "compression_stage": summary.compression_stage if summary else 0}}
    else:
        metrics = store.context_metrics(source, session_id, summary_details=True) if state else {
            "history_tokens": 0, "cards_active": 0, "last_seq": 0, "view_epoch": 0,
            "summary": {"exists": False, "card_id": None, "compression_stage": 0},
        }
    occupancy = RequestOccupancy(
        estimate_tokens(bundle.text) if bundle.text else 0, metrics["history_tokens"],
        estimate_tokens(tail_items[0].model_dump(mode="json")) if tail_items else 0,
        estimate_tokens(tools) if tools else 0, limit,
    )
    _, target = compression_history_budget(occupancy, compression_ratio, policy.history_cap)
    request_output_limit = max_output_tokens
    if needs_wire:
        items = [*protocol_items(snapshot.cards, model=str(provider.get("model") or "")),
                 *tail_items] if snapshot else tail_items
        input_tokens = estimate_request_tokens(bundle.text, items, tools)
        if state:
            input_tokens = store.calibrated_tokens(input_tokens, items=items)
        input_tokens = max(occupancy.total, input_tokens)
        request_output_limit = model_output_token_limit(
            capabilities, configured=max_output_tokens, input_tokens=input_tokens,
        ) if input_tokens < capacity["context_window_tokens"] else None
    window = {
        "input_limit_tokens": limit,
        "context_window_tokens": capacity["context_window_tokens"],
        "context_window_source": capacity["context_window_source"],
        "input_limit_source": capacity["input_limit_source"],
        "capability_unknown": capacity["capability_unknown"],
        "request_output_limit_tokens": request_output_limit,
        "output_reserve_tokens": capacity["output_reserve"],
        "capacity_tokens": configured,
        "compression_ratio": compression_ratio,
        "compression_threshold": threshold,
        "compression_target_tokens": target,
        "context_policy": policy.status("session" if inherited else "default"),
    } if live_window is None else live_window
    threshold, target = window["compression_threshold"], window["compression_target_tokens"]
    effective_limit, policy_status = window["input_limit_tokens"], window["context_policy"]
    result = {
        "user": user, "source": source, "session_id": session_id,
        "engine": "cardstream", "storage": "cards.sqlite3", "exists": bool(state),
        "lifecycle": state["lifecycle"] if state else "new",
        "context": {
            **metrics, "fixed_tokens": occupancy.fixed_tokens,
            "dynamic_tokens": occupancy.dynamic_tokens, "schema_tokens": occupancy.schema_tokens,
            "estimated_tokens_before": occupancy.total, "input_budget": effective_limit,
            "effective_token_limit": effective_limit, "capability_unknown": window["capability_unknown"],
            "context_window_tokens": window["context_window_tokens"],
            "context_window_source": window["context_window_source"],
            "input_limit_source": window["input_limit_source"],
            "request_output_limit_tokens": window["request_output_limit_tokens"],
            "compression_needed": bool(
                occupancy.history_tokens and (occupancy.total > effective_limit or
                    threshold is not None and target and occupancy.total > threshold)),
            "compression_threshold": threshold,
            "compression_target_tokens": target,
            "context_policy": policy_status,
            "measurement": "local_estimate",
        },
        "prompt": bundle.diagnostics,
        "policy": {"token_limit": window["capacity_tokens"], "output_reserve": window["output_reserve_tokens"],
                   "max_active_context_tokens": policy_status.get("manual_limit", soft_limit),
                   "compression_ratio": window["compression_ratio"],
                   "trigger_ratio": None if policy_status["mode"] == "auto" else .8,
                   "compression_unit": "card"},
    }
    if live_window is not None:
        result["live_window"] = live_window
    return result
