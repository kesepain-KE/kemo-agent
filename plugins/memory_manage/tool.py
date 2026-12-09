from __future__ import annotations

from pathlib import Path
from typing import Any

from run.config import load_config
from run.memory import read_memory_sources, recall_replacements, validate_memory_fragment_size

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
            "后台临时记忆整理禁止读取 important；临时重要记忆只能由三层临时记忆单向提炼"
        )
    if agent == "memory_temporary_important" and action not in {
        "list",
        "get",
    }:
        raise PermissionError(
            "memory_temporary_important 只能读取碎片，运行时只更新热画像和视图来源"
        )
    if action == "sources":
        result = read_memory_sources(root, user, memory_ref=memory_ref, tier=tier, filename=filename or "",
                                     archive_id=archive_id, limit=limit, offset=offset)
        if result is None:
            raise FileNotFoundError("memory_not_found：记忆不存在或引用已失效")
        return {"ok": True, "action": "sources", **result}
    if not tier:
        raise ValueError("该记忆操作需要 tier")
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
    if action in {"add", "edit"} and tier != "important" and content is not None:
        content, memory_type = validate_memory_fragment_size(
            content,
            memory_type,
            operation="手动新增记忆" if action == "add" else "手动编辑记忆",
            require_explicit_type=True,
        )
    config = load_config(user, root)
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
            raise ValueError("get 需要 filename")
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
    if action == "delete":
        if not filename:
            raise ValueError("delete 需要 filename")
        return delete_fragment(root, user, config, tier, filename)
    if action == "edit":
        if not filename or content is None:
            raise ValueError("edit 需要 filename 和 content")
        return edit_fragment(
            root,
            user,
            config,
            tier,
            filename,
            content,
            new_filename=new_filename,
            memory_type=memory_type,
        )
    if action == "add":
        if not filename or content is None:
            raise ValueError("add 需要 filename 和 content")
        return add_fragment(
            root,
            user,
            config,
            tier,
            filename,
            content,
            memory_type=memory_type,
        )
    raise ValueError(f"未知 memory_manage action：{action}")
