"""New contract handlers for the file tool family."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from plugins.file.browse_operations import (
    _run_copy, _run_delete, _run_list_dir, _run_make_dir, _run_move,
    _run_search, _run_stat, _run_tree_dir,
)
from plugins.file.patch_operations import execute_patch, preflight_patch
from plugins.file.tool import (
    _newline_style,
    _normalize_newlines,
    _read_preserving_format,
    _resolve_path,
    _result,
    _run_append,
    _run_edit,
    _run_hash,
    _run_read,
    _run_read_range,
    _run_write,
)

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
