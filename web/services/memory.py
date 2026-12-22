"""记忆浏览与人工维护领域服务。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from web.service import WebRunService

from pathlib import Path

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from cron.important_review import ImportantReview
from cron.system_tasks import start_important_review
from run.config import load_config, memory_prompt_injection
from run.memory import (
    TIERS,
    MemoryError as RuntimeMemoryError,
    MemoryStore,
    classification_status,
    contains_sensitive_credential,
    normalize_memory_filename,
    read_memory_sources,
)
from web.constants import IMPORTANT_MEMORY_MAX_HARD_CHARS
from web.errors import InvalidRequestError, NotFoundError
from web.services._io import (
    TEXT_DOCUMENT_MAX_CHARS,
    atomic_write as _atomic_write,
    validated_text as _validated_text,
)


_PREVIEW_CHARS = 160


class MemoryServiceMixin:
    if TYPE_CHECKING:
        require_user = WebRunService.require_user
        root: Path

    def memory_catalog(self, user, body, *, write):
        from run.memory import query_memory, update_catalog
        name = self.require_user(user)
        try:
            if write:
                return update_catalog(self.root, name, **body)
            return query_memory(self.root, name, **body)
        except (TypeError, ValueError, RuntimeMemoryError) as exc:
            raise InvalidRequestError(str(exc)) from None

    def memory_summary(self, user: Any, *, query: str = "") -> dict[str, Any]:
        name = self.require_user(user)
        from run.memory import iter_management_items
        query = query.strip()
        pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
        context = min(16, max(0, _PREVIEW_CHARS - len(query)))
        result = []
        for item in iter_management_items(self.root, name):
            content = str(item.get("content") or "")
            start = 0
            if pattern:
                # 只匹配管理列表可见字段，暂停条目的正文和标签已在读取时隐去。
                match = pattern.search(content)
                if not match and not any(pattern.search(value) for value in (item["filename"], *item["tags"])):
                    continue
                if match and len(content) > _PREVIEW_CHARS:
                    start = max(0, match.start() - context)
            result.append(
                {
                    "memory_ref": f"{item.get('tier')}:{item.get('filename')}",
                    "filename": str(item.get("filename") or ""),
                    "tier": str(item.get("tier") or ""),
                    **{key: item[key] for key in ("id", "revision", "paused", "tags", "importance", "classification_state")},
                    "weight": int(item.get("weight") or 0),
                    "created_at": str(item.get("created_at") or ""),
                    "content_updated_at": str(
                        item.get("content_updated_at") or item.get("updated_at") or ""
                    ),
                    "updated_at": str(item.get("updated_at") or ""),
                    "last_used_at": item.get("last_used_at"),
                    "tier_entered_at": item.get("tier_entered_at"),
                    "expires_at": item.get("expires_at"),
                    "timezone": "UTC",
                    "preview": content[start:start + _PREVIEW_CHARS],
                    "truncated": len(content) > _PREVIEW_CHARS,
                }
            )
        tiers = ("seven_days", "one_month", "half_year", "permanent")
        return {
            "user": name,
            "summary": {
                "total": len(result),
                **{
                    tier: sum(item["tier"] == tier for item in result) for tier in tiers
                },
            },
            "items": result,
        }

    def memory_item(self, user: Any, tier: Any, filename: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            normalized = normalize_memory_filename(filename)
            target_tier = str(tier or "")
            if target_tier not in TIERS:
                raise InvalidRequestError(f"tier 只允许 {', '.join(TIERS)}")
            store = MemoryStore(self.root, name, load_config(name, self.root))
            item = store.get_entry(target_tier, normalized, active_only=True)
        except RuntimeMemoryError as exc:
            raise InvalidRequestError(str(exc)) from None
        if item is None:
            raise NotFoundError(f"记忆不存在：{target_tier}/{normalized}")
        return {
            "user": name,
            "memory_ref": f"{item['tier']}:{item['filename']}",
            **item,
            **store.weight_status(item["tier"], item["filename"]),
        }

    def memory_sources(self, user: str, **query: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            result = read_memory_sources(self.root, name, **query)
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from None
        if result is None:
            raise NotFoundError("记忆不存在或引用已失效")
        return result

    def put_memory(
        self,
        user: Any,
        filename: Any,
        content: Any,
        tier: Any = None,
    ) -> dict[str, Any]:
        name = self.require_user(user)
        text = _validated_text(content, max_chars=TEXT_DOCUMENT_MAX_CHARS)
        if not text.strip():
            raise InvalidRequestError("记忆内容不能为空")
        if contains_sensitive_credential(text):
            raise InvalidRequestError("记忆内容包含疑似敏感凭据，已拒绝写入")
        try:
            normalized = normalize_memory_filename(filename)
            target_tier = tier if tier is not None else None
            if target_tier is not None and target_tier not in TIERS:
                raise InvalidRequestError(f"tier 只允许 {', '.join(TIERS)}")
            store = MemoryStore(self.root, name, load_config(name, self.root))
            item = store.put_fragment(normalized, text, tier=target_tier)
        except RuntimeMemoryError as exc:
            raise InvalidRequestError(str(exc)) from None
        return {
            "user": name,
            "memory_ref": f"{item['tier']}:{item['filename']}",
            **item,
            "updated": True,
            **store.weight_status(item["tier"], item["filename"]),
        }

    def delete_memory(self, user: Any, tier: Any, filename: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            normalized = normalize_memory_filename(filename)
            target_tier = str(tier or "")
            if target_tier not in TIERS:
                raise InvalidRequestError(f"tier 只允许 {', '.join(TIERS)}")
            store = MemoryStore(self.root, name, load_config(name, self.root))
            location = store.locate_in_tier(target_tier, normalized)
            if location is None:
                raise NotFoundError(f"记忆不存在：{target_tier}/{normalized}")
            deleted = store.delete_fragment(target_tier, location.filename)
        except RuntimeMemoryError as exc:
            raise InvalidRequestError(str(exc)) from None
        return {
            "user": name,
            "tier": target_tier,
            "memory_ref": f"{target_tier}:{location.filename}",
            "filename": location.filename,
            "deleted": deleted,
            "row_removed": deleted,
            "index_removed": False,
            "file_removed": False,
            "repaired_orphan": False,
        }

    def refresh_important_memory(self, user: Any) -> dict[str, Any]:
        name = self.require_user(user)
        return start_important_review(self.root, name, load_config(name, self.root))

    def important_memory(self, user: Any) -> dict[str, Any]:
        name = self.require_user(user)
        path = self.root / "users" / name / "memory_temporary_important.md"
        config = load_config(name, self.root)
        # Read progress first: a concurrent commit may require one more poll,
        # but never advertise success with the previous body.
        refresh = ImportantReview(self.root, name).status()
        store = MemoryStore(self.root, name, config)
        lifecycle, content, _ = store.important_view(
            enabled=memory_prompt_injection(config, kind="important"),
            budget=int((config.get("memory") or {}).get("important_memory_max_chars", 24000)),
        )
        lifecycle["refresh_status"] = refresh
        lifecycle.update(classification_status(store))
        try:
            stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            updated_at = stamp.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()
        except OSError:
            updated_at = ""
        return {
            "user": name,
            "path": f"users/{name}/memory_temporary_important.md",
            "content": content,
            "lifecycle": lifecycle,
            "size": len(content.encode()),
            "updated_at": updated_at,
        }

    def update_important_memory(self, user: Any, content: Any) -> dict[str, Any]:
        name = self.require_user(user)
        config = load_config(name, self.root)
        configured_limit = int(
            (config.get("memory") or {}).get(
                "important_memory_output_max_chars", IMPORTANT_MEMORY_MAX_HARD_CHARS
            )
        )
        text = _validated_text(
            content,
            max_chars=min(IMPORTANT_MEMORY_MAX_HARD_CHARS, max(1, configured_limit)),
        )
        if not text.strip():
            raise InvalidRequestError("临时重要记忆内容不能为空")
        if contains_sensitive_credential(text):
            raise InvalidRequestError("临时重要记忆包含疑似敏感凭据，已拒绝写入")
        path = self.root / "users" / name / "memory_temporary_important.md"
        with MemoryStore(self.root, name, config)._lock:
            _atomic_write(path, text.encode("utf-8"))
        # Editing the view does not rebuild its source provenance or revive it.
        return {**self.important_memory(name), "updated": True}
