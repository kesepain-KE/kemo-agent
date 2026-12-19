"""Text normalization, safe filenames and fragment limits (no storage access)."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from run.memory.rules import FILENAME_MAX_CHARS, MEMORY_FRAGMENT_TYPE_LIMITS, MemoryError

_WORD_RE = re.compile(r"[A-Za-z0-9_\-]+|[一-鿿]")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\r\n]')
_SECRET_RE = re.compile(
    r"(?i)(?:api[_ -]?key|token|password|passwd|secret|cookie|private[_ -]?key|验证码|密码|密钥|令牌)"
    r"""["'”’]?\s*(?::|=|：|是|为|is)\s*[^\s,;，；]{4,}|\bsk-[A-Za-z0-9_-]{8,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"""
)
_WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}


# Keep existing exception contracts for direct callers. Isolated tools transport
# the category, not the Python class or a possibly localized message.
class MemoryInputError(ValueError):
    category = "validation_error"


class FragmentValidationError(MemoryError):
    category = "validation_error"


class MemoryNotFound(FileNotFoundError):
    category = "precondition_failed"


class MemoryNameConflict(FileExistsError):
    category = "precondition_failed"


def _normalise_text(value: Any) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9一-鿿]+", "", unicodedata.normalize("NFKC", _normalise_text(value)).casefold())


def contains_sensitive_credential(text: str) -> bool:
    return bool(_SECRET_RE.search(text))


def normalize_memory_type(value: Any) -> str | None:
    """Normalize the promotion-only A/B granularity classification."""

    if value is None or not str(value).strip():
        return None
    normalized = unicodedata.normalize("NFKC", str(value)).strip().upper()
    aliases = {
        "A": "A",
        "A类": "A",
        "PROFILE": "A",
        "B": "B",
        "B类": "B",
        "FACT": "B",
    }
    memory_type = aliases.get(normalized)
    if memory_type is None:
        raise FragmentValidationError("memory_type 只允许 A 或 B")
    return memory_type


def validate_memory_fragment_size(
    content: Any,
    memory_type: Any = None,
    *,
    operation: str = "记忆晋升",
    require_explicit_type: bool = False,
) -> tuple[str, str | None]:
    """Normalize line endings and enforce the same code-point limit across granularities."""

    normalized_content = _normalise_text(content)
    if not normalized_content:
        raise FragmentValidationError(f"{operation}内容不能为空")
    normalized_type = normalize_memory_type(memory_type)
    if normalized_type is None:
        if len(normalized_content) > MEMORY_FRAGMENT_TYPE_LIMITS["A"]:
            raise FragmentValidationError(
                f"{operation}内容超过 {MEMORY_FRAGMENT_TYPE_LIMITS['A']} 字，必须先拆分"
            )
        return normalized_content, None
    limit = MEMORY_FRAGMENT_TYPE_LIMITS[normalized_type]
    if len(normalized_content) > limit:
        raise FragmentValidationError(
            f"{operation}的 {normalized_type} 类内容超过 {limit} 字，必须先拆分"
        )
    return normalized_content, normalized_type


def _tokens(text: str) -> set[str]:
    normal = unicodedata.normalize("NFKC", text).casefold()
    words = _WORD_RE.findall(normal)
    result = set(words)
    chinese = "".join(
        item for item in words if len(item) == 1 and "一" <= item <= "鿿"
    )
    result.update(
        chinese[index : index + 2] for index in range(max(0, len(chinese) - 1))
    )
    return {item for item in result if item}


def normalize_memory_filename(value: Any) -> str:
    title = unicodedata.normalize("NFKC", str(value or "")).strip()
    if title.casefold().endswith(".md"):
        title = title[:-3]
    title = _INVALID_FILENAME_RE.sub("", title)
    title = " ".join(title.split()).strip(" .")[:FILENAME_MAX_CHARS].strip(" .")
    if not title:
        raise FragmentValidationError("记忆文件名不能为空")
    if title.casefold() in _WINDOWS_RESERVED:
        title = f"_{title}"[:FILENAME_MAX_CHARS]
    return f"{title}.md"
