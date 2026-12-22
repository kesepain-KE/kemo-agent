"""Publish the user's derived temporary-important memory view and its sources."""

from __future__ import annotations

import os
import uuid
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from run.memory import (
    permitted,
    MemoryError,
    MemoryStore,
    PortraitConflict,
    contains_sensitive_credential,
    normalize_memory_filename,
)


IMPORTANT_FILENAME = "memory_temporary_important.md"
IMPORTANT_MEMORY_PLACEHOLDER = """# 临时重要记忆

> 此文件由 memory_temporary_important 子代理自动维护，权重仅次于永久记忆。

暂无可提取的重要记忆。当临时记忆层级中出现符合重要特征的碎片时，子代理会自动写入此文件。"""


def important_path(root: Path, user: str) -> Path:
    return root / "users" / user / IMPORTANT_FILENAME


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            if content and not content.endswith("\n"):
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_portrait(store):
    """Export a committed SQLite publication; serialize against replacement or revocation."""
    from run.memory import connection
    with connection(store.root, store.user, write=True) as db:
        current = db.execute("""SELECT body FROM memory_portrait p JOIN memory_meta m
                                ON m.key='portrait_export' AND p.revision=m.value""").fetchone()
        if not current:
            return "current"
        if db.execute("""SELECT 1 FROM memory_important_sources s JOIN memory_fragments f
                         ON f.id=s.fragment_id WHERE f.paused""").fetchone():
            return "blocked"
        try:
            _atomic_text(important_path(store.root, store.user), current["body"])
        except OSError:
            return "pending"
        db.execute("DELETE FROM memory_meta WHERE key='portrait_export'")
        return "published"


def write_important_memory(root: Path, user: str, content: str) -> None:
    body = content.strip() or IMPORTANT_MEMORY_PLACEHOLDER
    path = important_path(root, user)
    if contains_sensitive_credential(body):
        raise MemoryError("临时重要记忆包含疑似敏感凭据")
    _atomic_text(path, body)


def apply_important_memory_view(
    root: Path,
    user: str,
    config: dict[str, Any],
    content: str,
    featured: list[dict[str, Any]],
    *, expected_revision: tuple | None = None, segments=None, manifest=None, proposals=(), deferred=(),
) -> dict[str, Any]:
    body = content.strip() or IMPORTANT_MEMORY_PLACEHOLDER
    if len(body) > 24000 or contains_sensitive_credential(body):
        raise MemoryError("临时重要记忆过长或包含疑似敏感凭据")
    if not isinstance(featured, list):
        raise MemoryError("临时重要记忆来源必须是数组")

    store = MemoryStore(root, user, config)
    featured_names: list[str] = []
    reference_corrections: list[dict[str, str]] = []

    def resolve_location(tier: str, value: Any, field: str):
        requested = normalize_memory_filename(value)
        exact = store.locate_in_tier(tier, requested)
        if exact is not None:
            return exact
        scores = sorted(
            (
                (
                    SequenceMatcher(
                        None,
                        requested.casefold(),
                        str(item["filename"]).casefold(),
                    ).ratio(),
                    str(item["filename"]),
                )
                for item in store.load_tier(tier)
            ),
            reverse=True,
        )
        if not scores:
            return None
        best_score, best_name = scores[0]
        second_score = scores[1][0] if len(scores) > 1 else 0.0
        if best_score < 0.88 or best_score - second_score < 0.08:
            return None
        resolved = store.locate_in_tier(tier, best_name)
        if resolved is not None:
            reference_corrections.append(
                {
                    "field": field,
                    "tier": tier,
                    "requested": requested,
                    "resolved": resolved.filename,
                }
            )
        return resolved

    with store._lock:
        if expected_revision is not None and expected_revision != store.prompt_revision():
            raise PortraitConflict()
        for index, raw in enumerate(featured):
            if not isinstance(raw, dict):
                raise MemoryError(f"featured[{index}] 必须是对象")
            tier = str(raw.get("tier") or "").strip()
            if tier not in permitted(config):
                raise MemoryError(f"featured[{index}].tier 不是临时层")
            filename = normalize_memory_filename(raw.get("filename"))
            location = resolve_location(tier, filename, f"featured[{index}].filename")
            if location is None:
                raise MemoryError(f"临时重要记忆来源不存在：{tier}/{filename}")
            featured_names.append(location.filename)

        report: dict[str, Any] = {}
        featured_names = store.set_important_view_sources(
            featured_names, body=body, segments=segments, manifest=manifest, proposals=proposals,
            deferred=deferred, report=report)
        delivery = export_portrait(store)

    return {
        **report, "featured": featured_names, "export": delivery, "changed": True,
        "reference_corrections": reference_corrections,
    }


__all__ = [
    "IMPORTANT_FILENAME",
    "IMPORTANT_MEMORY_PLACEHOLDER",
    "apply_important_memory_view",
    "important_path",
    "write_important_memory",
]
