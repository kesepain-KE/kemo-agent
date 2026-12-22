from __future__ import annotations

from typing import Any

from plugins.memory_manage.memory_ops import apply_important_memory_view
from run.agents import AgentRunError, AgentCancelledError, AgentOutputError, AgentRunResult
from run.memory import MemoryStore, contains_sensitive_credential


DEFAULT_IMPORTANT_MEMORY_OUTPUT_MAX_CHARS = 24000
TRIGGERS = frozenset({"periodic_scan", "daily_consolidate"})


def _important_output_limit(config: dict[str, Any]) -> int:
    value = (config.get("memory") or {}).get(
        "important_memory_output_max_chars",
        DEFAULT_IMPORTANT_MEMORY_OUTPUT_MAX_CHARS,
    )
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return DEFAULT_IMPORTANT_MEMORY_OUTPUT_MAX_CHARS
    return min(value, DEFAULT_IMPORTANT_MEMORY_OUTPUT_MAX_CHARS)


def execute(context, input_data: dict[str, Any]) -> AgentRunResult:
    from run.memory import memory_writer_lease
    runner = context.runner
    if getattr(runner, "memory_review_leased", False):
        return _execute(context, input_data)
    if input_data.get("trigger") == "fragment_maintenance":
        raise AgentOutputError("碎片整理只能由后台维护任务领取")
    if input_data.get("trigger") == "skill_retry":
        raise AgentOutputError("技能转化只能由后台维护任务领取")
    lease = memory_writer_lease(runner.root, runner.user)
    try:
        return _execute(context, input_data)
    finally:
        lease.release()


def _execute(context, input_data: dict[str, Any]) -> AgentRunResult:
    from run.memory import (freeze, pages, render_segments, portrait_progress, reconcile_proposals,
                            contains_sensitive_payload, digest, review_page, apply_classifications, PortraitConflict)
    from run.infra import new_usage_total, record_provider_request, usage_from_dict
    trigger = input_data.get("trigger")
    if trigger == "fragment_maintenance":
        # Only the lease owner has the frozen revision map and can apply proposals.
        return context.run_model(input_data)
    if trigger == "skill_retry" and input_data.get("skill_retry_only") is True:
        return context.run_model(input_data)
    if trigger not in TRIGGERS:
        raise AgentOutputError("memory_temporary_important trigger 必须是 periodic_scan 或 daily_consolidate")
    store = MemoryStore(context.runner.root, context.runner.user, context.runner.config)
    revision = store.prompt_revision()
    only = input_data.get("classification_only") is True
    if only and not getattr(context.runner, "memory_review_leased", False):
        raise AgentOutputError("仅后台巡检可领取补分类任务")
    rows, manifest = freeze(store, review=True, classification_only=only)
    limit = _important_output_limit(context.runner.config)
    cancelled = getattr(context, "cancel_event", None)
    groups = list(pages(rows))
    proposals, deferred, segments, featured, body = [], [], [], [], ""
    checkpoint = digest([manifest, trigger, limit, only, [[r["id"] for r in page] for page in groups]])
    saved = portrait_progress(store, checkpoint) if len(groups) > 1 else []
    resumed = len(saved)
    usage = new_usage_total()
    result = None
    try:
        for index, page in enumerate(groups):
            if cancelled is not None and cancelled.is_set():
                raise AgentCancelledError("临时重要记忆更新已取消")
            if revision != store.prompt_revision():
                raise PortraitConflict()
            if index < resumed:
                data = saved[index]
            else:
                result = context.run_model({"trigger": trigger, "page": index + 1, "pages": len(groups),
                                            "classification_only": only, "sources": page,
                                            "target_chars": 0 if only else int(limit * 0.8) // len(groups)})
                record_provider_request(usage, usage_from_dict(result.usage))
                data = result.data
            if not isinstance(data, dict) or contains_sensitive_payload(data):
                raise ValueError("临时重要记忆格式错误或包含疑似敏感凭据")
            if only or "segments" in data:
                page_proposals, page_deferred = review_page(data, page, classification_only=only)
                render_segments(data.get("segments", []), page)
                segments.extend(data.get("segments", []))
                proposals.extend(page_proposals)
                deferred.extend(page_deferred)
                if cancelled is not None and cancelled.is_set():
                    raise AgentCancelledError("临时重要记忆更新已取消")
                if revision != store.prompt_revision():
                    raise PortraitConflict()
                if resumed <= index < len(groups) - 1:
                    saved.append(data)
                    portrait_progress(store, checkpoint, result=saved, manifest=manifest)
            else:
                if len(groups) > 1 or data.keys() - {"content", "featured"}:
                    raise ValueError("热画像只允许更新视图，不能协调或删除记忆碎片")
                if not isinstance(data.get("content"), str) or not isinstance(data.get("featured"), list):
                    raise ValueError("输出缺少 content 字符串或 featured 数组")
                body, featured = data["content"].strip(), data["featured"]
        if result is None:
            raise ValueError("缺少画像页")
        mapping = []
        if segments:
            body, mapping, featured = render_segments(segments, rows)
        if contains_sensitive_credential(body):
            raise ValueError("临时重要记忆包含疑似敏感凭据")
        if len(body) > limit:
            raise ValueError(f"临时重要记忆超过输出上限：{len(body)} > {limit}；请精简合并后重试")
        if revision != store.prompt_revision():
            raise PortraitConflict()
        if body and not featured:
            raise ValueError("非空画像必须绑定来源")
        if cancelled is not None and cancelled.is_set():
            raise AgentCancelledError("临时重要记忆更新已取消")
        if only:
            update = apply_classifications(store, manifest, proposals, deferred)
        else:
            update = apply_important_memory_view(
                store.root, store.user, store.config, body, featured, expected_revision=revision,
                segments=mapping, proposals=proposals, deferred=deferred, manifest=manifest,
            )
    except AgentRunError:
        raise
    except (ValueError, RuntimeError) as exc:
        error = AgentOutputError(f"临时重要记忆更新失败：{exc}")
        if isinstance(exc, PortraitConflict):
            stats = reconcile_proposals(store, rows, proposals, deferred)
            setattr(error, "classification_report", stats)
        elif saved and revision == store.prompt_revision():
            portrait_progress(store, checkpoint, result=[], manifest=manifest)
        raise error from exc
    result.metadata["important_memory_update"] = {**update, "pages": len(groups), "covered": len(rows), "resumed_pages": resumed}
    if len(groups) > 1:
        result.usage = usage
    return result
