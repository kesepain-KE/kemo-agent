from __future__ import annotations

from pathlib import Path
from typing import Any

from run.config import load_config
from run.memory import (
    MEMORY_WRITE_ACTIONS, MemoryError, MemoryInputError, MemoryNotFound, MemoryStore, read_memory_sources,
    recall_replacements, validate_memory_fragment_size,
)

from plugins.memory_manage.memory_ops import (
    add_fragment,
    delete_fragment,
    edit_fragment,
    get_fragment,
    list_entries,
    search_by_content,
    search_many,
    search_by_title,
)


def _with_replacements(root, user, result, matches):
    refs = tuple(dict.fromkeys(m["memory_ref"] for m in matches
                               if not m["memory_ref"].startswith("important:")))
    if refs and (facts := recall_replacements(root, user, refs=refs)):
        result["fact_replacements"] = facts
    return result


def run(
    action: str,
    tier: str = "",
    query: str | None = None,
    queries: list[dict[str, Any]] | None = None,
    filename: str | None = None,
    content: str | None = None,
    new_filename: str | None = None,
    memory_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    compact: bool = False,
    include_content: bool = False,
    page_char_limit: int = 80_000,
    context_chars: int = 240,
    case_sensitive: bool = False,
    match_mode: str = "keywords",
    regex: bool = False,
    memory_ref: str = "",
    archive_id: str = "",
    tiers=None, domains=None, tags=None, tag_mode="any", validity=None,
    importance=None, confidence=None, sort=None, cursor="", as_of=None,
    id=None, revision=None, depth=1, kinds=None,
    changes: list[dict[str, Any]] | None = None,
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    root = Path(context["root"]).resolve()
    user = str(context["user"])
    agent = str(context.get("agent") or "")
    agent_trigger = str(context.get("agent_trigger") or "")
    if agent == "self_improve" and action not in {
        "search_by_title",
        "search_by_content",
        "search_many",
    }:
        raise PermissionError(
            "self_improve 只能用 memory_manage 搜索；候选和晋升由运行时原子持久化"
        )
    if (
        agent == "self_improve"
        and agent_trigger != "manual_review"
        and tier == "important"
    ):
        raise PermissionError(
            "前线提取禁止读取 important；热画像不能作为新的来源证据"
        )
    if agent == "memory_temporary_important" and action not in {
        "list",
        "get",
    }:
        raise PermissionError(
            "memory_temporary_important 只能读取碎片，运行时只更新热画像和视图来源"
        )
    if action in {"query", "neighbors"}:
        from run.memory import query_memory
        return query_memory(root, user, action=action, query=query or "", tiers=tiers, domains=domains,
                            tags=tags, tag_mode=tag_mode, validity=validity, importance=importance,
                            confidence=confidence, sort=sort, cursor=cursor, limit=limit, as_of=as_of,
                            id=id, depth=depth, kinds=kinds)
    if action == "sources":
        result = read_memory_sources(root, user, memory_ref=memory_ref, tier=tier, filename=filename or "",
                                     archive_id=archive_id, limit=limit, offset=offset)
        if result is None:
            raise MemoryNotFound("memory_not_found：记忆不存在或引用已失效")
        return {"ok": True, "action": "sources", **result}
    if not tier and action != "maintain":
        raise MemoryInputError("该记忆操作需要 tier")
    if tier == "important" and action not in {
        "list",
        "get",
        "search_by_title",
        "search_by_content",
        "search_many",
    }:
        raise PermissionError(
            "important 是只读热画像，禁止通过 memory_manage 直接写入或删除"
        )
    expected = None
    if action in MEMORY_WRITE_ACTIONS:
        from run.memory import exact_memory_filename, expected_snapshot, maintain_online

        if agent or context.get("memory_intent_current") is not True:
            raise PermissionError("仅当前主对话可修改记忆；如有新引导，请先处理后再决定")
        snapshots = context.get("memory_snapshots") or {}
        if action == "maintain":
            if (tier or filename or memory_ref or id is not None or revision is not None
                    or new_filename is not None or content is not None):
                raise MemoryInputError("maintain 只在 changes 内逐项指定目标，不传顶层定位参数")
            store = MemoryStore(root, user, load_config(user, root))
            return maintain_online(store, changes, snapshots=snapshots)
        if not filename:
            raise MemoryInputError(f"{action} 需要 filename")
        if tier is None:
            raise MemoryInputError(f"{action} 需要 tier")
        filename = str(exact_memory_filename(filename))
        ref = f"{tier}:{filename}"
        if memory_ref and memory_ref.casefold() != ref.casefold():
            raise MemoryInputError("memory_ref 与 tier、filename 不一致")
        if action != "add":
            expected = expected_snapshot(ref, snapshots, id, revision)
        if action == "forget":
            result = delete_fragment(root, user, load_config(user, root), tier, filename,
                                     expected=expected, require_snapshot=True)
            return {**result, "action": "forget"}
        if action == "delete":
            store = MemoryStore(root, user, load_config(user, root))
            item = {"op": "archive", "memory_ref": ref, "id": id, "revision": revision}
            result = maintain_online(store, [item], snapshots=snapshots)
            change = result["results"][0]
            if change["status"] == "rejected":
                raise MemoryInputError(change["reason"])
            key = change["archive_ids"][0]
            removed = change["status"] == "applied"
            return {"ok": True, "action": "delete", "status": "archived" if removed else "already_archived",
                    "forgotten": False, "deleted": removed, "row_removed": removed, "archived": True, "tier": tier,
                    "filename": change["memory_ref"].partition(":")[2], "memory_ref": change["memory_ref"],
                    "archive_id": key, "archive_export": result["exports"][key]}
        if action == "add" and tier not in {"seven_days", "permanent"}:
            raise PermissionError("临时记忆从 seven_days 开始，由框架按有效证据晋升")
        if action == "edit":
            if tier == "permanent" and expected is None:
                raise PermissionError("永久编辑需要原条目的读取版本或 id、revision")
            if new_filename is not None:
                new_filename = exact_memory_filename(new_filename)
    if action in {"add", "edit"} and content is not None:
        content, memory_type = validate_memory_fragment_size(
            content,
            memory_type,
            operation="手动新增记忆" if action == "add" else "手动编辑记忆",
            require_explicit_type=True,
        )
    config = load_config(user, root)
    if agent == "memory_temporary_important" and tier == "important":
        # A rebuild must not learn a removed/corrected fact from its previous output.
        if not MemoryStore(root, user, config).important_view_is_current():
            return {"ok": True, "action": action, "tier": tier, "content": "", "featured_sources": [],
                    "entries": [], "total": 0, "has_more": False, "rebuild_required": True}
    if action == "list":
        return list_entries(
            root,
            user,
            config,
            tier,
            limit=limit,
            offset=offset,
            compact=compact,
            include_content=include_content,
            page_char_limit=page_char_limit,
        )
    if action == "get":
        if not filename:
            raise MemoryInputError("get 需要 filename")
        result = get_fragment(root, user, config, tier, filename)
        return result if agent else _with_replacements(root, user, result, (result,))
    if action == "search_by_title":
        result = search_by_title(
            root,
            user,
            config,
            tier,
            query or "",
            limit=limit,
            case_sensitive=case_sensitive,
            match_mode=match_mode,
            regex=regex,
        )
        return result if agent else _with_replacements(root, user, result, result["matches"])
    if action == "search_by_content":
        result = search_by_content(
            root,
            user,
            config,
            tier,
            query or "",
            limit=limit,
            context_chars=context_chars,
            case_sensitive=case_sensitive,
            match_mode=match_mode,
            regex=regex,
        )
        return result if agent else _with_replacements(root, user, result, result["matches"])
    if action == "search_many":
        if agent == "self_improve":
            include_content = True
        result = search_many(
            root,
            user,
            config,
            tier,
            queries or [],
            limit=limit,
            context_chars=context_chars,
            case_sensitive=case_sensitive,
            match_mode=match_mode,
            regex=regex,
            include_content=include_content,
        )
        return result if agent else _with_replacements(
            root, user, result, (m for item in result["results"] for m in item["matches"]),
        )
    if action == "edit":
        if not filename or content is None:
            raise MemoryInputError("edit 需要 filename 和 content")
        return edit_fragment(
            root,
            user,
            config,
            tier,
            filename,
            content,
            new_filename=new_filename,
            memory_type=memory_type,
            expected=expected,
        )
    if action == "add":
        if not filename or content is None:
            raise MemoryInputError("add 需要 filename 和 content")
        return add_fragment(
            root,
            user,
            config,
            tier,
            filename,
            content,
            memory_type=memory_type,
        )
    raise MemoryInputError(f"未知 memory_manage action：{action}")


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    if isinstance(error, PermissionError):
        code, category, repair = "permission_denied", "permission_denied", "use_allowed_tool_or_context"
    elif isinstance(error, MemoryNotFound):
        code, category, repair = "memory_not_found", "not_found", "refresh_search_results"
    elif isinstance(error, (MemoryInputError, ValueError)):
        code, category, repair = "invalid_arguments", "validation_error", "correct_arguments"
    else:
        code, category, repair = "memory_error", "tool_error", "inspect_request_and_retry"
    return {
        "ok": False,
        "operation": operation,
        "error": {
            "code": code,
            "category": category,
            "message": str(error),
            "repair_action": repair,
        },
    }


def _new_call(operation: str, action: str, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    try:
        result = run(action, context=context, **kwargs)
    except (PermissionError, MemoryInputError, MemoryNotFound, MemoryError, ValueError) as error:
        return _new_failure(operation, error)
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    return value


def _resolve_ref(memory_ref: str = "", tier: str = "", filename: str = "") -> tuple[str, str]:
    ref = str(memory_ref or "").strip()
    if ref:
        ref_tier, separator, ref_name = ref.partition(":")
        if not separator or not ref_tier or not ref_name:
            raise MemoryInputError("memory_ref 必须形如 tier:filename")
        if tier and tier != ref_tier:
            raise MemoryInputError("memory_ref 与 tier 不一致")
        if filename and filename != ref_name:
            raise MemoryInputError("memory_ref 与 filename 不一致")
        return ref_tier, ref_name
    if not tier or not filename:
        raise MemoryInputError("需要 memory_ref 或同时提供 tier 与 filename")
    return tier, filename


def memory_search(
    *,
    context: dict[str, Any],
    query: str | None = None,
    queries: list[dict[str, Any]] | None = None,
    fields: str = "all",
    tier: str = "all",
    limit: int = 50,
    context_chars: int = 240,
    include_content: bool = False,
    match_mode: str = "keywords",
    regex: bool = False,
    case_sensitive: bool = False,
    tiers: list[str] | None = None,
    domains: list[str] | None = None,
    tags: list[str] | None = None,
    tag_mode: str = "any",
    validity: list[str] | None = None,
    importance: list[str] | None = None,
    confidence: list[str] | None = None,
    cursor: str = "",
    as_of: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "desc",
    **kwargs: Any,
) -> dict[str, Any]:
    structured = any(value is not None and value != [] for value in (
        tiers, domains, tags, validity, importance, confidence,
    )) or bool(cursor) or bool(sort_by) or bool(as_of)
    if structured:
        sort = [{"field": sort_by, "order": sort_order}] if sort_by else None
        result = _new_call(
            "memory_search", "query", context,
            tier=tier, query=query or "", tiers=tiers, domains=domains,
            tags=tags, tag_mode=tag_mode, validity=validity,
            importance=importance, confidence=confidence,
            sort=sort, cursor=cursor, limit=limit, as_of=as_of,
        )
        return result
    if queries:
        return _new_call(
            "memory_search", "search_many", context,
            tier=tier, queries=queries, limit=limit,
            context_chars=context_chars, case_sensitive=case_sensitive,
            match_mode=match_mode, regex=regex, include_content=include_content,
        )
    text = query or ""
    if fields == "title":
        return _new_call(
            "memory_search", "search_by_title", context,
            tier=tier, query=text, limit=limit,
            case_sensitive=case_sensitive, match_mode=match_mode, regex=regex,
        )
    if fields == "content":
        return _new_call(
            "memory_search", "search_by_content", context,
            tier=tier, query=text, limit=limit,
            context_chars=context_chars, case_sensitive=case_sensitive,
            match_mode=match_mode, regex=regex,
        )
    if not text.strip():
        raise MemoryInputError("query 不能为空")
    result = _new_call(
        "memory_search", "search_many", context,
        tier=tier, queries=[{"title": text, "content": text}],
        limit=limit, context_chars=context_chars,
        case_sensitive=case_sensitive, match_mode=match_mode,
        regex=regex, include_content=include_content,
    )
    if result.get("ok") is True and isinstance(result.get("results"), list):
        matches: list[dict[str, Any]] = []
        total = 0
        for group in result["results"]:
            if isinstance(group, dict):
                matches.extend(group.get("matches") or [])
                total += int(group.get("total_matches") or len(group.get("matches") or []))
        result["matches"] = matches
        result["total"] = total
        result["truncated"] = any(bool(group.get("truncated")) for group in result["results"] if isinstance(group, dict))
    return result


def memory_list(
    tier: str,
    *,
    context: dict[str, Any],
    limit: int = 50,
    offset: int = 0,
    compact: bool = False,
    include_content: bool = False,
    page_char_limit: int = 80_000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "memory_list", "list", context,
        tier=tier, limit=limit, offset=offset, compact=compact,
        include_content=include_content, page_char_limit=page_char_limit,
    )


def memory_get(
    *,
    context: dict[str, Any],
    memory_ref: str = "",
    tier: str = "",
    filename: str = "",
    relation: str | None = None,
    id: str | None = None,
    depth: int = 1,
    kinds: list[str] | None = None,
    archive_id: str = "",
    limit: int = 50,
    offset: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    if relation == "neighbors":
        return _new_call(
            "memory_get", "neighbors", context,
            id=id, depth=depth, kinds=kinds, limit=limit,
        )
    ref_tier, ref_name = _resolve_ref(memory_ref, tier, filename)
    if relation == "sources":
        canonical = f"{ref_tier}:{ref_name}"
        return _new_call(
            "memory_get", "sources", context,
            memory_ref=canonical, tier=ref_tier, filename=ref_name,
            archive_id=archive_id, limit=limit, offset=offset,
        )
    return _new_call(
        "memory_get", "get", context, tier=ref_tier, filename=ref_name,
    )


def memory_add(
    *,
    context: dict[str, Any],
    content: str,
    memory_ref: str = "",
    tier: str = "",
    filename: str = "",
    memory_type: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        ref_tier, ref_name = _resolve_ref(memory_ref, tier, filename)
    except MemoryInputError as error:
        return _new_failure("memory_add", error)
    return _new_call(
        "memory_add", "add", context,
        tier=ref_tier, filename=ref_name, content=content, memory_type=memory_type,
    )


def memory_update(
    *,
    context: dict[str, Any],
    content: str,
    memory_ref: str = "",
    tier: str = "",
    filename: str = "",
    new_filename: str | None = None,
    memory_type: str | None = None,
    id: str | None = None,
    revision: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        ref_tier, ref_name = _resolve_ref(memory_ref, tier, filename)
    except MemoryInputError as error:
        return _new_failure("memory_update", error)
    return _new_call(
        "memory_update", "edit", context,
        tier=ref_tier, filename=ref_name, content=content,
        new_filename=new_filename, memory_type=memory_type,
        id=id, revision=revision,
    )


def memory_archive(
    *,
    context: dict[str, Any],
    memory_ref: str = "",
    tier: str = "",
    filename: str = "",
    id: str | None = None,
    revision: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        ref_tier, ref_name = _resolve_ref(memory_ref, tier, filename)
    except MemoryInputError as error:
        return _new_failure("memory_archive", error)
    return _new_call(
        "memory_archive", "delete", context,
        tier=ref_tier, filename=ref_name, id=id, revision=revision,
    )


def memory_forget(
    *,
    context: dict[str, Any],
    memory_ref: str = "",
    tier: str = "",
    filename: str = "",
    id: str | None = None,
    revision: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        ref_tier, ref_name = _resolve_ref(memory_ref, tier, filename)
    except MemoryInputError as error:
        return _new_failure("memory_forget", error)
    return _new_call(
        "memory_forget", "forget", context,
        tier=ref_tier, filename=ref_name, id=id, revision=revision,
    )


def memory_maintain(
    *,
    context: dict[str, Any],
    changes: list[dict[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("memory_maintain", "maintain", context, changes=changes)
