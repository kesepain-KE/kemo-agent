"""文件操作工具 — 读写、编辑、搜索、校验和目录操作。kemo-agent 原生插件。"""

import fnmatch
import hashlib
import json
import locale
import os
import re
from pathlib import Path
from typing import Any

from plugins.file.text_editing import (
    DEFAULT_READ_MAX_BYTES as _DEFAULT_READ_MAX_BYTES,
    MAX_READ_BYTES_LIMIT as _MAX_READ_BYTES_LIMIT,
    append_encoding as _append_encoding,
    atomic_write_bytes as _atomic_write_bytes,
    bounded_line_snapshot as _bounded_line_snapshot,
    byte_limit as _byte_limit,
    column as _column,
    convert_newlines as _convert_newlines,
    count_lines_fast as _count_lines_fast,
    dominant_newline as _dominant_newline,
    is_same_or_child as _is_same_or_child,
    line_entries as _line_entries,
    line_parts as _line_parts,
    newline_near as _newline_near,
    newline_style as _newline_style,
    newline_tokens as _newline_tokens,
    normalize_newlines as _normalize_newlines,
    normalized_with_boundaries as _normalized_with_boundaries,
    payload_encoding as _payload_encoding,
    preview_lines as _preview_lines,
    range_text as _range_text,
    read_preserving_format as _read_preserving_format,
    read_tail_bytes as _read_tail_bytes,
    read_text as _read,
    read_with_encoding as _read_with_encoding,
    read_with_encoding_bytes as _read_with_encoding_bytes,
    resolve_path as _resolve_path,
    result as _result,
    strip_trailing_newlines as _strip_trailing_newlines,
    text_bom as _text_bom,
    validate_expected_hash as _validate_expected_hash,
    validate_expected_text as _validate_expected_text,
)


_DEFAULT_SEARCH_FILE_MAX_BYTES = 52_428_800
_DEFAULT_DIR_PAGE_SIZE = 200
_MAX_DIR_PAGE_SIZE = 1000
_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
}
_BINARY_EXTENSIONS = {
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".bin",
    ".dat",
    ".db",
    ".sqlite",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".ico",
    ".webp",
    ".svgz",
    ".mp3",
    ".mp4",
    ".avi",
    ".mkv",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".zst",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".ttf",
    ".otf",
    ".woff",
    ".woff2",
    ".eot",
    ".pyc",
    ".pyo",
    ".class",
    ".o",
    ".obj",
    ".a",
    ".lib",
    ".iso",
    ".img",
    ".dmg",
    ".vmdk",
    ".qcow2",
    ".pkl",
    ".pickle",
    ".npy",
    ".npz",
    ".parquet",
    ".avro",
}


# ── 读取 ──────────────────────────────────────────────────────────


def _run_read(
    path: str, encoding: str = "", max_bytes: int = 0, **_kw: Any
) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        if p.is_dir():
            raise IsADirectoryError(f"目标是目录，不能作为文件读取: {path}")
        raise FileNotFoundError(f"文件不存在: {path}")
    limit = _byte_limit(max_bytes)
    file_size = p.stat().st_size
    read_size = min(file_size, limit)
    with p.open("rb") as handle:
        raw = handle.read(read_size)
    snapshot_hash = hashlib.sha256(raw).hexdigest() if read_size == file_size else ""
    content, used_encoding = _read_with_encoding_bytes(
        raw,
        encoding,
        allow_incomplete_tail=file_size > limit,
    )
    content = _normalize_newlines(content)
    return _result(
        True,
        path=path,
        content=content,
        sha256=snapshot_hash,
        sha256_complete=read_size == file_size,
        size=file_size,
        read_bytes=len(raw),
        truncated=file_size > limit,
        encoding=used_encoding,
    )


_READ_RANGE_RESULT_CHARS = 80_000


def _limit_range_result(
    result: dict[str, Any], selected: list[str], first_line: int, *, tail_mode: bool
) -> dict[str, Any]:
    # Allow for both legacy content and numbered lines, JSON escapes, and the
    # enclosing card. Never publish a clipped line as editable full text.
    remaining = _READ_RANGE_RESULT_CHARS - len(json.dumps(result, ensure_ascii=False))
    entries: list[dict[str, Any]] = []
    offsets = range(len(selected) - 1, -1, -1) if tail_mode else range(len(selected))
    for offset in offsets:
        text = selected[offset]
        row = {"line": first_line + offset, "text": text}
        if 2 * len(text) <= remaining:
            size = (
                len(json.dumps(text, ensure_ascii=False))
                + len(json.dumps(row, ensure_ascii=False))
                + 4
            )
            if size <= remaining:
                entries.append(row)
                remaining -= size
                continue
        result["truncated"] = True
        if not entries:
            result["line_preview"] = {
                "line": row["line"], "text": text[:2_000], "total_chars": len(text)
            }
        break
    if tail_mode:
        entries.reverse()
    return {
        **result,
        "content": [entry["text"] for entry in entries],
        "lines": entries,
        "shown": len(entries),
        "start_line": entries[0]["line"] if entries else 0,
        "end_line": entries[-1]["line"] if entries else 0,
    }


def _run_read_range(
    path: str,
    start_line: int = 0,
    end_line: int = 0,
    tail: int = 0,
    max_lines: int = 500,
    encoding: str = "",
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        if p.is_dir():
            raise IsADirectoryError(f"目标是目录，不能作为文件读取: {path}")
        raise FileNotFoundError(f"文件不存在: {path}")
    limit = _byte_limit(max_bytes)
    maximum_lines = min(max(1, int(max_lines)), 50_000)
    requested_tail = max(0, int(tail))
    with p.open("rb") as handle:
        file_size = os.fstat(handle.fileno()).st_size
        clipped_tail = bool(requested_tail and file_size > limit)
        if clipped_tail:
            raw, codec = _read_tail_bytes(handle, file_size, limit, encoding)
        else:
            raw, codec = handle.read(min(file_size, limit)), encoding
    complete = not clipped_tail and len(raw) == file_size
    text, used_encoding = _read_with_encoding_bytes(
        raw, codec,
        allow_incomplete_tail=not complete and not requested_tail,
        detect_bom=not clipped_tail,
    )
    lines = text.splitlines()
    if not complete and not requested_tail and lines and not text.endswith(("\n", "\r")):
        lines.pop()
    total_lines, estimated = (
        (len(lines), False) if complete else _count_lines_fast(p, encoding)
    )
    if estimated:
        total_lines = max(total_lines, len(lines))

    if requested_tail:
        selected = lines[-min(requested_tail, maximum_lines):]
        first_line = max(0, total_lines - len(selected)) + 1
        truncated = len(selected) < min(requested_tail, max(total_lines, len(lines)))
        if clipped_tail and estimated and len(selected) < requested_tail:
            truncated = True
    else:
        start = max(1, int(start_line or 1)) - 1
        end = min(len(lines), int(end_line)) if end_line > 0 else len(lines)
        selected = lines[start:min(end, start + maximum_lines)]
        first_line = start + 1
        truncated = not complete or end > start + maximum_lines

    return _limit_range_result(
        _result(
            True,
            path=path,
            content=[],
            lines=[],
            start_line=0,
            end_line=0,
            shown=0,
            line_numbers_estimated=bool(requested_tail and estimated),
            sha256=hashlib.sha256(raw).hexdigest() if complete else "",
            sha256_complete=complete,
            total_lines=total_lines,
            total_lines_estimated=estimated,
            tail_mode=bool(requested_tail),
            truncated=truncated,
            encoding=used_encoding,
        ),
        selected,
        first_line,
        tail_mode=bool(requested_tail),
    )


# ── 写入 ──────────────────────────────────────────────────────────


def _run_write(
    path: str, content: str = "", encoding: str = "", **_kw: Any
) -> dict[str, Any]:
    p = Path(path)
    requested_encoding = encoding or "utf-8"
    written = content.encode(requested_encoding)
    snapshot_text, used_encoding = _read_with_encoding_bytes(
        written, requested_encoding, replace=False
    )
    lines, total_lines, snapshot_truncated = _bounded_line_snapshot(
        _normalize_newlines(snapshot_text)
    )
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(p, written)
    return _result(
        True,
        action="write",
        path=path,
        size=len(written),
        sha256=hashlib.sha256(written).hexdigest(),
        sha256_complete=True,
        encoding=used_encoding,
        total_lines=total_lines,
        shown=len(lines),
        lines=lines,
        snapshot_truncated=snapshot_truncated,
    )


def _run_append(
    path: str, content: str = "", encoding: str = "", **_kw: Any
) -> dict[str, Any]:
    p = Path(path)
    codec = _append_encoding(p, encoding)
    added = content.encode(codec)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("ab") as handle:
        handle.write(added)
    return _result(True, path=path, appended=len(added))


# ── 编辑 ──────────────────────────────────────────────────────────


def _run_edit(
    path: str,
    content: str | None = None,
    new_text: str | None = None,
    edit_mode: str = "replace_text",
    old_text: str = "",
    expected_old_text: str | None = None,
    expected_hash: str = "",
    expected_count: int = 1,
    line: int = 1,
    column: int = 1,
    end_line: int = 0,
    end_column: int = 0,
    encoding: str = "",
    **_kw: Any,
) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    if content is not None and new_text is not None and content != new_text:
        raise ValueError("content 与 new_text 同时提供时必须完全一致")
    delete_mode = edit_mode in {"delete_line", "delete_range"}
    if delete_mode and (content not in (None, "") or new_text not in (None, "")):
        raise ValueError(f"{edit_mode} 不接受 new_text/content；删除范围由行号决定")
    if not delete_mode and content is None and new_text is None:
        raise ValueError("edit 需要提供 new_text（旧版调用可继续使用 content）")
    replacement_text = (
        "" if delete_mode else (new_text if new_text is not None else content)
    )
    assert replacement_text is not None
    if edit_mode == "replace_range" and replacement_text == "":
        raise ValueError("replace_range 不接受空 new_text；删除整行请使用 delete_range")

    original, used_encoding, original_bytes = _read_preserving_format(
        p, encoding
    )
    before_hash = hashlib.sha256(original_bytes).hexdigest()
    _validate_expected_hash(expected_hash, before_hash)
    original_lines = original.splitlines(keepends=True)
    total_lines = len(original_lines)
    dominant_ending = _dominant_newline(original)
    replacements = 1
    changed_lines = 0

    if edit_mode == "insert":
        idx = line - 1
        if idx < 0 or idx >= total_lines:
            raise ValueError(f"插入行号 {line} 超出范围 (共 {total_lines} 行)")
        body, ending = _line_parts(original_lines[idx])
        col = _column(body, column)
        if not str(expected_hash or "").strip():
            raise ValueError("insert 必须提供 read/read_range 返回的 expected_hash")
        inserted = _convert_newlines(replacement_text, ending or dominant_ending)
        original_lines[idx] = body[:col] + inserted + body[col:] + ending
        updated = "".join(original_lines)
        changed_lines = 1
    elif edit_mode == "replace_line":
        idx = line - 1
        if idx < 0 or idx >= total_lines:
            raise ValueError(f"行号 {line} 超出范围 (共 {total_lines} 行)")
        current_body, ending = _line_parts(original_lines[idx])
        _validate_expected_text(
            expected_old_text,
            current_body,
            label=f"replace_line 第 {line} 行",
        )
        body = _strip_trailing_newlines(replacement_text)
        body = _convert_newlines(body, ending or dominant_ending)
        original_lines[idx] = body + ending
        updated = "".join(original_lines)
        changed_lines = 1
    elif edit_mode == "replace_range":
        start_index = line - 1
        end_index = (end_line or line) - 1
        if (
            start_index < 0
            or start_index >= total_lines
            or end_index < start_index
            or end_index >= total_lines
        ):
            raise ValueError(
                f"替换行范围无效: {line}-{end_line or line} (共 {total_lines} 行)"
            )
        first, _ = _line_parts(original_lines[start_index])
        last, last_ending = _line_parts(original_lines[end_index])
        start_column = _column(first, column, label="起始列号")
        finish_column = _column(last, end_column or (len(last) + 1), label="结束列号")
        if start_index == end_index and finish_column < start_column:
            raise ValueError("结束列不能早于起始列")
        _validate_expected_text(
            expected_old_text,
            _range_text(
                original_lines,
                start_index,
                end_index,
                start_column,
                finish_column,
            ),
            label=f"replace_range 第 {line}-{end_line or line} 行",
        )
        body = _strip_trailing_newlines(replacement_text)
        body = _convert_newlines(body, last_ending or dominant_ending)
        replacement = first[:start_column] + body + last[finish_column:] + last_ending
        original_lines[start_index : end_index + 1] = [replacement]
        updated = "".join(original_lines)
        changed_lines = end_index - start_index + 1
    elif edit_mode in {"delete_line", "delete_range"}:
        start_index = line - 1
        if edit_mode == "delete_line" and end_line not in {0, line}:
            raise ValueError("delete_line 只能删除 line 指定的一行")
        end_index = (
            start_index if edit_mode == "delete_line" else (end_line or line) - 1
        )
        if (
            start_index < 0
            or start_index >= total_lines
            or end_index < start_index
            or end_index >= total_lines
        ):
            raise ValueError(
                f"删除行范围无效: {line}-{end_line or line} (共 {total_lines} 行)"
            )
        if column != 1 or end_column not in {0}:
            raise ValueError(f"{edit_mode} 只删除完整行，不接受 column/end_column")
        current = "\n".join(
            _line_parts(original_lines[index])[0]
            for index in range(start_index, end_index + 1)
        )
        _validate_expected_text(
            expected_old_text,
            current,
            label=f"{edit_mode} 第 {line}-{end_line or line} 行",
        )
        del original_lines[start_index : end_index + 1]
        updated = "".join(original_lines)
        changed_lines = end_index - start_index + 1
    elif edit_mode == "replace_text":
        if not old_text:
            raise ValueError("replace_text 模式需要 old_text")
        normalized, boundaries = _normalized_with_boundaries(original)
        normalized_old = _normalize_newlines(old_text)
        occurrences = normalized.count(normalized_old)
        if expected_count >= 0 and occurrences != expected_count:
            raise ValueError(f"期望匹配 {expected_count} 次，实际匹配 {occurrences} 次")
        matches: list[tuple[int, int]] = []
        cursor = 0
        while (
            normalized_old and (match := normalized.find(normalized_old, cursor)) >= 0
        ):
            matches.append((boundaries[match], boundaries[match + len(normalized_old)]))
            cursor = match + len(normalized_old)
        pieces: list[str] = []
        cursor = 0
        touched_lines: set[int] = set()
        for start, end in matches:
            pieces.append(original[cursor:start])
            ending = _newline_near(original, start, end, dominant_ending)
            pieces.append(_convert_newlines(replacement_text, ending))
            touched_lines.add(
                original.count("\n", 0, start)
                + original.count("\r", 0, start)
                - original.count("\r\n", 0, start)
                + 1
            )
            cursor = end
        pieces.append(original[cursor:])
        updated = "".join(pieces)
        replacements = occurrences
        changed_lines = len(touched_lines)
    else:
        raise ValueError(f"未知编辑模式: {edit_mode}")

    changed = updated != original
    if not changed:
        return _result(
            True,
            path=path,
            original_chars=len(original),
            new_chars=len(updated),
            mode=edit_mode,
            changed=False,
            replacements=0,
            changed_lines=0,
            newline_style=_newline_style(original),
            before_hash=before_hash,
            after_hash=before_hash,
            preview=_preview_lines(original, line),
        )

    marker, _ = _text_bom(original_bytes, encoding)
    updated_bytes = marker + updated.encode(_payload_encoding(used_encoding))
    after_hash = hashlib.sha256(updated_bytes).hexdigest()
    _atomic_write_bytes(p, updated_bytes)
    return _result(
        True,
        path=path,
        original_chars=len(original),
        new_chars=len(updated),
        mode=edit_mode,
        changed=True,
        replacements=replacements,
        changed_lines=changed_lines,
        newline_style=_newline_style(updated),
        before_hash=before_hash,
        after_hash=after_hash,
        preview=_preview_lines(updated, line),
    )


# ── 目录与元数据 ──────────────────────────────────────────────────



from plugins.file.browse_operations import (
    _run_copy,
    _run_delete,
    _run_exists,
    _run_hash,
    _run_list_dir,
    _run_make_dir,
    _run_move,
    _run_search,
    _run_stat,
    _run_tree_dir,
)
from plugins.file.patch_operations import execute_patch, preflight_patch


def _new_root(context: dict[str, Any]) -> Path:
    return Path(context.get("root") or Path.cwd()).resolve()


def _new_fail(path: str, code: str, message: str, *, repair_action: str = "", **details: Any) -> dict[str, Any]:
    return _result(
        False,
        path=path,
        error={
            "code": code,
            "message": message,
            "repair_action": repair_action,
            **details,
        },
    )


def _strip_legacy_fields(value: dict[str, Any], operation: str) -> dict[str, Any]:
    cleaned = {key: item for key, item in value.items() if key != "action"}
    cleaned["operation"] = operation
    return cleaned


def _newline_of(path: Path, encoding: str, fallback: str = "") -> str:
    try:
        with path.open("rb") as handle:
            prefix = handle.read(65_536)
        text = prefix.decode(encoding or "utf-8", errors="ignore")
    except (OSError, LookupError):
        text = fallback
    return _newline_style(text)


def _manual_change(root: Path, *targets: Path):
    from store.runtime.bindings import manual_change

    return manual_change(root, *targets)


def read_file(
    path: str,
    *,
    context: dict[str, Any],
    start_line: int = 0,
    end_line: int = 0,
    tail: int = 0,
    max_lines: int = 500,
    max_bytes: int = 0,
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        range_mode = bool(start_line or end_line or tail or max_lines != 500)
        if range_mode:
            result = _run_read_range(
                str(resolved), start_line=start_line, end_line=end_line,
                tail=tail, max_lines=max_lines, encoding=encoding, max_bytes=max_bytes,
            )
            shown = result.get("shown") or 0
            result["next_start_line"] = (
                int(result.get("end_line") or 0) + 1
                if result.get("truncated") and shown else None
            )
        else:
            result = _run_read(str(resolved), encoding=encoding, max_bytes=max_bytes)
            result["total_lines"] = len(str(result.get("content") or "").splitlines())
            result["next_start_line"] = None
        result = _strip_legacy_fields(result, "read_file")
        result["newline"] = _newline_of(
            resolved, str(result.get("encoding") or ""), str(result.get("content") or ""),
        )
        return result
    except (OSError, ValueError) as error:
        return _new_fail(path, "read_failed", str(error), repair_action="check_path_and_encoding")


def write_file(
    path: str,
    content: str,
    *,
    context: dict[str, Any],
    overwrite: bool = False,
    expected_sha256: str = "",
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        if resolved.is_dir():
            return _new_fail(path, "is_directory", "目标是目录，不能作为文件写入", repair_action="choose_file_path")
        existed = resolved.is_file()
        current_hash = hashlib.sha256(resolved.read_bytes()).hexdigest() if existed else ""
        if existed and not overwrite:
            return _new_fail(
                path, "file_exists", "文件已存在；如需覆盖请显式设置 overwrite=true",
                repair_action="set_overwrite_true_or_choose_new_path",
                current_sha256=current_hash,
            )
        if expected_sha256:
            if not existed or expected_sha256.strip().casefold() != current_hash:
                return _new_fail(
                    path, "stale_file", "expected_sha256 与当前文件不一致，拒绝写入",
                    repair_action="reread_then_retry",
                    current_sha256=current_hash or None,
                )
        with _manual_change(root, resolved):
            result = _run_write(path=str(resolved), content=content, encoding=encoding)
        result = _strip_legacy_fields(result, "write_file")
        result.update({
            "created": not existed,
            "overwritten": existed,
            "before_sha256": current_hash or None,
        })
        return result
    except OSError as error:
        return _new_fail(path, "write_failed", str(error), repair_action="check_path_and_permissions")
    except Exception as error:
        from store.runtime.contracts import StoreError

        if isinstance(error, StoreError):
            return _new_fail(path, "store_conflict", str(error), repair_action="refresh_workspace_and_retry")
        raise


def append_file(
    path: str,
    content: str,
    *,
    context: dict[str, Any],
    expected_sha256: str = "",
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        if resolved.is_dir():
            return _new_fail(path, "is_directory", "目标是目录，不能追加", repair_action="choose_file_path")
        existed = resolved.is_file()
        before_hash = hashlib.sha256(resolved.read_bytes()).hexdigest() if existed else ""
        if expected_sha256 and (
            not existed or expected_sha256.strip().casefold() != before_hash
        ):
            return _new_fail(
                path, "stale_file", "expected_sha256 与当前文件不一致，拒绝追加",
                repair_action="reread_then_retry",
                current_sha256=before_hash or None,
            )
        with _manual_change(root, resolved):
            result = _run_append(path=str(resolved), content=content, encoding=encoding)
        after_hash = hashlib.sha256(resolved.read_bytes()).hexdigest() if resolved.is_file() else ""
        result = _strip_legacy_fields(result, "append_file")
        result.update({"before_sha256": before_hash or None, "after_sha256": after_hash})
        return result
    except OSError as error:
        return _new_fail(path, "append_failed", str(error), repair_action="check_path_and_permissions")
    except ValueError as error:
        return _new_fail(path, "invalid_append", str(error), repair_action="check_encoding")


def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    *,
    context: dict[str, Any],
    replace_all: bool = False,
    expected_sha256: str = "",
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        if not resolved.is_file():
            return _new_fail(path, "not_found", "文件不存在", repair_action="check_path")
        before_bytes = resolved.read_bytes()
        current_hash = hashlib.sha256(before_bytes).hexdigest()
        if expected_sha256 and expected_sha256.strip().casefold() != current_hash:
            return _new_fail(
                path, "stale_file", "expected_sha256 与当前文件不一致，拒绝编辑",
                repair_action="reread_then_retry",
                current_sha256=current_hash,
            )
        if old_text == new_text:
            return _new_fail(
                path, "no_change", "old_text 与 new_text 相同，未执行编辑",
                repair_action="provide_different_new_text",
            )
        original, _, _ = _read_preserving_format(resolved, encoding)
        normalized = _normalize_newlines(original)
        normalized_old = _normalize_newlines(old_text)
        occurrences = normalized.count(normalized_old) if normalized_old else 0
        if occurrences == 0:
            return _new_fail(
                path, "no_match", "old_text 在当前文件中未找到",
                repair_action="reread_file_and_supply_exact_old_text",
            )
        if occurrences > 1 and not replace_all:
            return _new_fail(
                path, "ambiguous_match",
                f"old_text 匹配 {occurrences} 次，不唯一；请补充上下文或设置 replace_all=true",
                repair_action="add_context_or_replace_all",
                matches=occurrences,
            )
        with _manual_change(root, resolved):
            result = _run_edit(
                path=str(resolved), new_text=new_text, edit_mode="replace_text",
                old_text=old_text, expected_hash=expected_sha256 or "",
                expected_count=1 if not replace_all else -1, encoding=encoding,
            )
        result = _strip_legacy_fields(result, "edit_file")
        result["matches"] = occurrences
        return result
    except OSError as error:
        return _new_fail(path, "edit_failed", str(error), repair_action="check_path_and_permissions")
    except ValueError as error:
        return _new_fail(path, "invalid_edit", str(error), repair_action="reread_file_and_retry")


def edit_lines(
    path: str,
    mode: str,
    line: int,
    *,
    context: dict[str, Any],
    new_text: str | None = None,
    end_line: int = 0,
    column: int = 1,
    end_column: int = 0,
    expected_old_text: str | None = None,
    expected_sha256: str = "",
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        if not resolved.is_file():
            return _new_fail(path, "not_found", "文件不存在", repair_action="check_path")
        with _manual_change(root, resolved):
            result = _run_edit(
                path=str(resolved), new_text=new_text, edit_mode=mode,
                expected_old_text=expected_old_text, expected_hash=expected_sha256,
                line=line, column=column, end_line=end_line, end_column=end_column,
                encoding=encoding,
            )
        return _strip_legacy_fields(result, "edit_lines")
    except OSError as error:
        return _new_fail(path, "edit_failed", str(error), repair_action="check_path_and_permissions")
    except ValueError as error:
        return _new_fail(path, "invalid_edit", str(error), repair_action="reread_file_and_retry")


def search_files(
    pattern: str,
    *,
    context: dict[str, Any],
    path: str = ".",
    file_glob: str = "",
    context_lines: int = 0,
    max_results: int = 50,
    regex: bool = False,
    include_hidden: bool = False,
    max_file_bytes: int = 0,
    encoding: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        result = _run_search(
            str(resolved), query=pattern, mode="content", file_glob=file_glob,
            max_results=max_results, context_lines=context_lines, regex=regex,
            include_hidden=include_hidden, max_file_bytes=max_file_bytes, encoding=encoding,
        )
        result = _strip_legacy_fields(result, "search_files")
        result.pop("query", None)
        result["pattern"] = pattern
        return result
    except (OSError, ValueError) as error:
        return _new_fail(path, "search_failed", str(error), repair_action="check_pattern_and_path")


def find_files(
    pattern: str,
    *,
    context: dict[str, Any],
    path: str = ".",
    limit: int = 200,
    include_hidden: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        result = _run_search(
            str(resolved), query=pattern, mode="name", max_results=limit,
            include_hidden=include_hidden,
        )
        result = _strip_legacy_fields(result, "find_files")
        result.pop("query", None)
        result["pattern"] = pattern
        return result
    except (OSError, ValueError) as error:
        return _new_fail(path, "find_failed", str(error), repair_action="check_pattern_and_path")


def list_dir(
    path: str,
    *,
    context: dict[str, Any],
    limit: int = 200,
    offset: int = 0,
    include_hidden: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        result = _run_list_dir(
            str(resolved), offset=offset, limit=limit, include_hidden=include_hidden,
        )
        return _strip_legacy_fields(result, "list_dir")
    except (OSError, ValueError) as error:
        return _new_fail(path, "list_failed", str(error), repair_action="check_directory_path")


def tree_dir(
    path: str,
    *,
    context: dict[str, Any],
    max_depth: int = 2,
    max_entries: int = 200,
    offset: int = 0,
    include_hidden: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        result = _run_tree_dir(
            str(resolved), max_depth=max_depth, max_entries=max_entries,
            offset=offset, include_hidden=include_hidden,
        )
        return _strip_legacy_fields(result, "tree_dir")
    except (OSError, ValueError) as error:
        return _new_fail(path, "tree_failed", str(error), repair_action="check_directory_path")


def file_info(
    path: str,
    *,
    context: dict[str, Any],
    algorithm: str = "sha256",
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        if not resolved.exists():
            return _result(
                True, operation="file_info", path=str(resolved), exists=False,
                type=None, algorithm=algorithm, hash=None,
            )
        result = _run_stat(str(resolved))
        result = _strip_legacy_fields(result, "file_info")
        result["exists"] = True
        result["algorithm"] = algorithm
        result["hash"] = None
        if resolved.is_file():
            hashed = _run_hash(str(resolved), algorithm=algorithm)
            result["hash"] = hashed.get("hash")
            result["algorithm"] = hashed.get("algorithm", algorithm)
        return result
    except (OSError, ValueError) as error:
        return _new_fail(path, "info_failed", str(error), repair_action="check_path")


def apply_patch(
    patch_text: str,
    *,
    context: dict[str, Any],
    expected_files: dict[str, str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    operations, preflight_error = preflight_patch(
        patch_text, root=root, expected_files=expected_files or {},
    )
    if preflight_error is not None:
        files = preflight_error.pop("files", [])
        if not files:
            files = [
                {
                    "path": op.path,
                    "action": op.kind,
                    "status": "rejected",
                    "diff": op.diff,
                    "error": op.error,
                }
                for op in operations
            ]
        return {
            "ok": False,
            "operation": "apply_patch",
            "preflight_ok": False,
            "atomic": False,
            "partial": False,
            "applied_count": 0,
            "failed_count": len(files),
            "files": files,
            "diff": "".join(item.get("diff") or "" for item in files),
            "error": preflight_error,
        }
    result = execute_patch(operations, root=root)
    result["operation"] = "apply_patch"
    return result


def move_path(
    path: str,
    dst_path: str,
    *,
    context: dict[str, Any],
    overwrite: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        destination = _resolve_path(dst_path, root)
        with _manual_change(root, resolved, destination):
            result = _run_move(
                path=str(resolved), dst_path=str(destination), overwrite=overwrite,
            )
        return _strip_legacy_fields(result, "move_path")
    except (OSError, ValueError) as error:
        return _new_fail(path, "move_failed", str(error), repair_action="check_source_and_destination")


def copy_path(
    path: str,
    dst_path: str,
    *,
    context: dict[str, Any],
    overwrite: bool = False,
    recursive: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        destination = _resolve_path(dst_path, root)
        with _manual_change(root, destination):
            result = _run_copy(
                path=str(resolved), dst_path=str(destination),
                overwrite=overwrite, recursive=recursive,
            )
        return _strip_legacy_fields(result, "copy_path")
    except (OSError, ValueError) as error:
        return _new_fail(path, "copy_failed", str(error), repair_action="check_source_and_destination")


def make_dir(
    path: str,
    *,
    context: dict[str, Any],
    recursive: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        with _manual_change(root, resolved):
            result = _run_make_dir(str(resolved), parents=recursive)
        return _strip_legacy_fields(result, "make_dir")
    except (OSError, ValueError) as error:
        return _new_fail(path, "mkdir_failed", str(error), repair_action="check_path_and_recursive")


def delete_path(
    path: str,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    root = _new_root(context)
    try:
        resolved = _resolve_path(path, root)
        with _manual_change(root, resolved):
            result = _run_delete(str(resolved))
        return _strip_legacy_fields(result, "delete_path")
    except (OSError, ValueError) as error:
        return _new_fail(path, "delete_failed", str(error), repair_action="check_path")



# ── 分发 ──────────────────────────────────────────────────────────

_ACTIONS = {
    "exists": _run_exists,
    "read": _run_read,
    "read_range": _run_read_range,
    "write": _run_write,
    "append": _run_append,
    "edit": _run_edit,
    "list_dir": _run_list_dir,
    "tree_dir": _run_tree_dir,
    "stat": _run_stat,
    "search": _run_search,
    "hash": _run_hash,
    "copy": _run_copy,
    "move": _run_move,
    "make_dir": _run_make_dir,
    "delete": _run_delete,
}


def run(
    action: str, path: str, *, context: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    handler = _ACTIONS.get(action)
    if handler is None:
        raise ValueError(f"未知 action: {action}，可选: {', '.join(sorted(_ACTIONS))}")
    root = Path(context.get("root") or Path.cwd()).resolve()
    try:
        resolved_path = _resolve_path(path, root)
        targets = []
        if action in {"copy", "move"} and kwargs.get("dst_path"):
            destination = _resolve_path(str(kwargs["dst_path"]), root)
            kwargs["dst_path"] = str(destination)
            targets.append(destination)
        if action in {"write", "append", "edit", "make_dir", "move", "delete"}:
            targets.append(resolved_path)
        if targets:
            from store.runtime.bindings import manual_change
            from store.runtime.contracts import StoreError
            try:
                with manual_change(root, *targets):
                    return handler(path=str(resolved_path), **kwargs)
            except StoreError as error:
                return _result(False, path=path, error=str(error), action=action)
        return handler(path=str(resolved_path), **kwargs)
    except OSError as error:
        return _result(False, path=path, error=str(error), action=action)
