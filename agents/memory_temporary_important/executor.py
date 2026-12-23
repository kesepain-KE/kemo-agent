from __future__ import annotations

from copy import deepcopy
from typing import Any

from plugins.memory_manage.memory_ops import apply_important_memory_view
from run.agents import AgentRunError, AgentCancelledError, AgentOutputError, AgentRunResult
from run.memory import (
    MemoryStore, PortraitConflict, PortraitPageError, apply_classifications, contains_sensitive_credential,
    contains_sensitive_payload, digest, freeze, pages, portrait_progress, reconcile_proposals,
    render_segments, review_page,
)


DEFAULT_IMPORTANT_MEMORY_OUTPUT_MAX_CHARS = 24000
PAGE_REPAIR_LIMIT = 2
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


def _guard_output(value: Any) -> None:
    if contains_sensitive_payload(value):
        raise AgentOutputError("临时重要记忆包含疑似敏感凭据", stage="sensitive")


def _normalize_page(data, page):
    """Accept lossless wire variations, never infer a missing source or revision."""
    if not isinstance(data, dict):
        return data
    ids = {str(row["id"]): row["id"] for row in page}
    revisions = {row["id"]: row["revision"] for row in page}

    def source(value):
        return ids.get(value, value) if isinstance(value, str) else value

    result = deepcopy(data)
    for field in ("segments", "proposals", "deferred"):
        if field != "segments" and field in result and result[field] is None:
            result[field] = []
        items = result.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if field == "segments":
                values = item.get("sources")
                if type(values) in (int, str):
                    values = [values]
                if isinstance(values, list):
                    item["sources"] = [source(value) for value in values]
                continue
            for name, version in (("id", "revision"), ("target", "target_revision")):
                if name not in item:
                    continue
                ident = item[name] = source(item[name])
                if type(ident) is int and ident in revisions and item.get(version) == str(revisions[ident]):
                    item[version] = revisions[ident]
    return result


def _validate_page(data, payload):
    _guard_output(data)
    if not isinstance(data, dict):
        raise PortraitPageError("review_page", "invalid_page_shape", "画像页必须为 JSON 对象")
    only, page = payload["classification_only"], payload["sources"]
    if only or "segments" in data:
        reviewed = review_page(data, page, classification_only=only)
        render_segments(data.get("segments", []), page)
        return reviewed
    # Preserve the single-page legacy view contract, never combine it with segmented pages.
    if payload["pages"] > 1 or data.keys() - {"content", "featured"}:
        raise PortraitPageError("review_page", "invalid_page_shape", "热画像只允许更新视图，不能协调或删除记忆碎片")
    if not isinstance(data.get("content"), str) or not isinstance(data.get("featured"), list):
        raise PortraitPageError("review_page", "invalid_page_shape", "输出缺少 content 字符串或 featured 数组")
    return [], []


def _generate_page(context, payload, check_current, state):
    page, pages = payload["page"], payload["pages"]
    # A transport retry re-enters the executor. It must repeat the pending request,
    # not start a new correction budget or discard its feedback.
    while True:
        feedback = state.get("repair")
        if feedback and feedback["page"] != page:
            raise AgentOutputError("[resume:portrait_conflict] 纠错页与进度不一致")
        attempt = feedback["attempt"] if feedback else 0
        request = {**payload, "repair": feedback} if feedback else payload
        try:
            result = context.run_model(request)
            data = _normalize_page(result.data, payload["sources"])
            proposals, deferred = _validate_page(data, payload)
            if data != result.data:
                state["normalized"] = state.get("normalized", 0) + 1
                result.data = data
            state.pop("repair", None)
            state["repairs"] = state.get("repairs", 0) + attempt
            return result, proposals, deferred
        except PortraitPageError as exc:
            stage, code, reason = exc.stage, exc.code, str(exc)
        except AgentOutputError as exc:
            # Transport failures, unrelated output errors and timeouts are not page repairs.
            if exc.stage not in {"json_parse", "schema", "empty_output", "sensitive"}:
                raise
            if exc.stage == "sensitive" or contains_sensitive_credential(exc.raw_text):
                raise AgentOutputError(
                    f"画像页 {page}/{pages} [sensitive:sensitive_payload] 包含疑似敏感凭据",
                    stage="sensitive",
                ) from None
            stage = exc.stage
            code, reason = {
                "json_parse": ("invalid_json", "只返回一个完整的 JSON 对象，不要重复字段、拼接对象或省略值"),
                "schema": ("invalid_schema", "按要求的字段和类型返回完整对象"),
                "empty_output": ("empty_output", "上次响应没有最终正文，务必在最终正文中返回 JSON 对象"),
            }[stage]
        check_current(recheck_sources=True)
        if attempt >= PAGE_REPAIR_LIMIT:
            raise AgentOutputError(
                f"画像页 {page}/{pages} [{stage}:{code}] {reason}；"
                f"来源数={len(payload['sources'])}，已重答 {attempt} 次",
                stage=stage,
            )
        state["repair"] = {
            "page": page, "attempt": attempt + 1, "stage": stage, "code": code,
            "allowed_ids": [row["id"] for row in payload["sources"]],
            "instruction": f"{reason}。仅使用本页 sources 中的 id 和 revision，重新返回本页完整 JSON；"
                           "核对 segments 的 text、sources 及 proposals、deferred；补分类不写 segments。",
        }


def _execute(context, input_data: dict[str, Any]) -> AgentRunResult:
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
    result = None

    # Keep previous cards only while the frozen authorization and page boundaries
    # still match, including across the host's independent transport retries.
    retry = getattr(context, "retry_state", None)
    state = retry.auxiliary.setdefault("portrait_review", {}) if retry else {}
    if state.setdefault("frozen", (checkpoint, revision)) != (checkpoint, revision):
        raise AgentOutputError("[resume:portrait_conflict] 巡检期间记忆发生变化，请重新更新")

    def check_current(*, recheck_sources=False):
        if cancelled is not None and cancelled.is_set():
            raise AgentCancelledError("临时重要记忆更新已取消")
        if revision != store.prompt_revision() or (recheck_sources and freeze(store)[1] != manifest):
            raise PortraitConflict()

    if hasattr(context, "json_output_guard"):
        context.json_output_guard = _guard_output
    try:
        for index, page in enumerate(groups):
            check_current()
            payload = {"trigger": trigger, "page": index + 1, "pages": len(groups),
                       "classification_only": only, "sources": page,
                       "target_chars": 0 if only else int(limit * 0.8) // len(groups)}
            if index < resumed:
                data = saved[index]
                try:
                    page_proposals, page_deferred = _validate_page(data, payload)
                except AgentOutputError as exc:
                    # Invalidate unusable saved progress through the existing failure path.
                    raise ValueError(f"画像页 {index + 1}/{len(groups)} [sensitive:sensitive_payload] 缓存不可用") from exc
            else:
                result, page_proposals, page_deferred = _generate_page(context, payload, check_current, state)
                data = result.data
            if only or "segments" in data:
                segments.extend(data.get("segments", []))
                proposals.extend(page_proposals)
                deferred.extend(page_deferred)
                check_current()
                if resumed <= index < len(groups) - 1:
                    saved.append(data)
                    portrait_progress(store, checkpoint, result=saved, manifest=manifest)
            else:
                body, featured = data["content"].strip(), data["featured"]
        if result is None:
            raise ValueError("缺少画像页")
        mapping = []
        if segments:
            body, mapping, featured = render_segments(segments, rows)
        if contains_sensitive_credential(body):
            raise ValueError("[sensitive:sensitive_payload] 临时重要记忆包含疑似敏感凭据")
        if len(body) > limit:
            raise ValueError(f"[global_limit:global_output_limit] 临时重要记忆超过输出上限：{len(body)} > {limit}；请精简合并后重试")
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
        prefix = "[publish:portrait_conflict] " if isinstance(exc, PortraitConflict) else ""
        error = AgentOutputError(f"临时重要记忆更新失败：{prefix}{exc}")
        if isinstance(exc, PortraitConflict):
            stats = reconcile_proposals(store, rows, proposals, deferred)
            setattr(error, "classification_report", stats)
        elif saved and revision == store.prompt_revision():
            portrait_progress(store, checkpoint, result=[], manifest=manifest)
        raise error from exc
    # AgentRunner returns cumulative usage for this task, including failed answers.
    result.metadata["important_memory_update"] = {
        **update, "pages": len(groups), "covered": len(rows), "resumed_pages": resumed,
        "page_repairs": state.get("repairs", 0), "normalized_pages": state.get("normalized", 0),
    }
    return result
