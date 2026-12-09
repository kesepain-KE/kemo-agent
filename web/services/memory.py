"""记忆浏览与人工维护领域服务。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from web.service import WebRunService

from pathlib import Path

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from run.config import load_config, memory_prompt_injection
from run.memory import (
    TIERS,
    DefragBusyError,
    MemoryError as RuntimeMemoryError,
    MemoryStore,
    confirm_replacement,
    contains_sensitive_credential,
    latest_duplicate_report,
    merge_duplicate,
    normalize_memory_filename,
    preview_replacement,
    read_memory_sources,
    scan_duplicates,
    utc_now,
)
from web.constants import IMPORTANT_MEMORY_MAX_HARD_CHARS
from web.errors import ConflictError, InvalidRequestError, NotFoundError
from web.services._io import (
    TEXT_DOCUMENT_MAX_CHARS,
    atomic_write as _atomic_write,
    validated_text as _validated_text,
)


class MemoryServiceMixin:
    if TYPE_CHECKING:
        require_user = WebRunService.require_user
        root: Path

    def memory_summary(self, user: Any) -> dict[str, Any]:
        name = self.require_user(user)
        config = load_config(name, self.root)
        items = MemoryStore(self.root, name, config).list_items()
        result = []
        for item in items:
            content = str(item.get("content") or "")
            result.append(
                {
                    "memory_ref": f"{item.get('tier')}:{item.get('filename')}",
                    "filename": str(item.get("filename") or ""),
                    "tier": str(item.get("tier") or ""),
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
                    "preview": content[:160],
                    "truncated": len(content) > 160,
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
            item = store.get_entry(target_tier, normalized)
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

    def memory_replacement_preview(self, user: str, older_ref: str, newer_ref: str) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            return preview_replacement(self.root, name, older_ref, newer_ref)
        except FileNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from None

    def record_memory_replacement(self, user: str, **fields: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            return confirm_replacement(self.root, name, **fields)
        except FileNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from None

    def memory_duplicate_report(self, user: str, *, scan: bool = False) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            return (scan_duplicates if scan else latest_duplicate_report)(self.root, name)
        except DefragBusyError as exc:
            raise ConflictError(str(exc)) from None

    def merge_memory_duplicate(self, user: str, older_ref: str, newer_ref: str, snapshot: str) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            return merge_duplicate(self.root, name, older_ref, newer_ref, snapshot=snapshot)
        except DefragBusyError as exc:
            raise ConflictError(str(exc)) from None
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from None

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
            existing = store.locate(normalized)
            if existing is None:
                store.create_fragment(target_tier or "seven_days", normalized, text)
                existing = store.locate(normalized)
            else:
                if target_tier and target_tier != existing.tier:
                    if existing.tier == "permanent":
                        raise RuntimeMemoryError("永久记忆不能降级到临时层")
                    rank = {tier_name: index for index, tier_name in enumerate(TIERS)}
                    if rank[target_tier] < rank[existing.tier]:
                        raise RuntimeMemoryError("临时记忆只能向更长期层级晋升")
                store.edit_fragment(
                    existing.tier, existing.filename, text, now=utc_now()
                )
                if target_tier and target_tier != existing.tier:
                    existing = store.locate_in_tier(existing.tier, normalized)
                    if existing is None:
                        raise RuntimeMemoryError(f"记忆更新后无法定位：{normalized}")
                    store._promote_location(existing, target_tier, utc_now())
                existing = store.locate(normalized)
            if existing is None:
                raise RuntimeMemoryError(f"记忆写入后无法定位：{normalized}")
            item = store.get_entry(existing.tier, existing.filename)
            if item is None:
                raise RuntimeMemoryError(f"记忆写入后无法读取：{normalized}")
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

    def important_memory(self, user: Any) -> dict[str, Any]:
        name = self.require_user(user)
        path = self.root / "users" / name / "memory_temporary_important.md"
        if not path.is_file():
            raise NotFoundError("临时重要记忆不存在")
        content = path.read_text("utf-8")
        config = load_config(name, self.root)
        lifecycle = MemoryStore(self.root, name, config).important_view_status()
        if not content.strip():
            lifecycle = {
                "status": "empty", "is_current": False,
                "reason_codes": ["empty_content"], "reason": "当前没有记忆内容。",
            }
        lifecycle["prompt_eligible"] = bool(
            lifecycle["is_current"]
            and memory_prompt_injection(config, kind="important")
            and int((config.get("memory") or {}).get("important_memory_max_chars", 20000)) > 0
        )
        return {
            "user": name,
            "path": f"users/{name}/memory_temporary_important.md",
            "content": content,
            "lifecycle": lifecycle,
            "size": len(content.encode()),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .isoformat(),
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
        _atomic_write(path, text.encode("utf-8"))
        # Editing the view does not rebuild its source provenance or revive it.
        return {**self.important_memory(name), "updated": True}
