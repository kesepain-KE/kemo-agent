"""Text normalization, safe filenames and fragment limits (no storage access)."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from run.memory.rules import FILENAME_MAX_CHARS, MEMORY_FRAGMENT_TYPE_LIMITS, MemoryError

_WORD_RE = re.compile(r"[A-Za-z0-9_\-]+")
_NON_HAN_RE = re.compile(r"[^一-鿿]+")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\r\n]')
_CREDENTIAL_LITERAL = re.compile(
    r"(?i)(?<![a-z0-9_])sk-[a-z0-9_-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_CREDENTIAL_KEY = (
    r"(?i)(?:api[_ -]?key|token|password|passwd|secret|cookie|private[_ -]?key|验证码|密码|密钥|令牌)"
    r"""["'”’]?\s*"""
)
_EXPLICIT_ASSIGNMENT = re.compile(_CREDENTIAL_KEY + r"(?:[:=：]|is\b)\s*[^\s,;，；]{4,}")
_NARRATIVE_ASSIGNMENT = re.compile(_CREDENTIAL_KEY + r"[是为]\s*([^\s,;，；。！？、]+)")
# Exempt unquoted policy descriptions, never explicit assignments or arbitrary Han passphrases.
_POLICY_DESCRIPTION = re.compile(
    r"(?:边界|原则|底线|敏感(?:数据|信息)|隐私(?:信息)?|保密信息|机密信息|敏感凭据)"
    r"""[”’"')）}\]]*"""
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
    if _CREDENTIAL_LITERAL.search(text) or _EXPLICIT_ASSIGNMENT.search(text):
        return True
    return any(len(value) >= 4 and not _POLICY_DESCRIPTION.fullmatch(value)
               for value in _NARRATIVE_ASSIGNMENT.findall(text))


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
    result = set(_WORD_RE.findall(normal))
    chinese = _NON_HAN_RE.sub("", normal)
    result.update(chinese)
    result.update(
        chinese[index : index + 2] for index in range(max(0, len(chinese) - 1))
    )
    return result


def token_overlap(terms: set[str], text: str) -> set[str]:
    """Match query tokens without building a set of all document bigrams."""
    if not terms:
        return set()
    if len(terms) > 32:
        return terms.intersection(_tokens(text))
    normal = unicodedata.normalize("NFKC", text).casefold()
    han = {term for term in terms if not term.isascii()}
    hits = {term for term in han if term in normal}
    if len(han) != len(terms):
        hits.update(terms.intersection(_WORD_RE.findall(normal)))
    # _tokens joins Han characters across punctuation, words and field boundaries.
    missing = [term for term in han - hits if len(term) == 2 and term[0] in hits and term[1] in hits]
    if missing:
        chinese = _NON_HAN_RE.sub("", normal)
        hits.update(term for term in missing if term in chinese)
    return hits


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
