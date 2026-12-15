"""Web 领域服务共享的原子文件与文本边界工具。"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
import uuid

from web.constants import TEXT_DOCUMENT_MAX_CHARS
from web.errors import InvalidRequestError, WebServiceError
from run.infra import invalidate_source_cache


def atomic_write(path: Path, data: bytes, *, check_temporary: Callable[[Path], None] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    handle = temporary.open("xb")
    try:
        with handle:
            if check_temporary is not None:
                check_temporary(temporary)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        invalidate_source_cache(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def restore_tombstone(tombstone: Path, target: Path) -> None:
    if tombstone.exists() and not target.exists():
        try:
            os.replace(tombstone, target)
        except OSError as error:
            raise WebServiceError(f"删除失败且无法恢复原目录，请检查暂存目录：{tombstone.name}") from error


def validated_text(
    value: Any,
    *,
    field: str = "content",
    max_chars: int = TEXT_DOCUMENT_MAX_CHARS,
) -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(f"{field} 必须是字符串")
    if len(value) > max_chars:
        raise InvalidRequestError(f"{field} 超过最大长度 {max_chars}")
    return value
