"""Multi-file patch parsing, preflight, diff generation and non-atomic apply."""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import hashlib
from pathlib import Path
from typing import Any

from plugins.file.text_editing import (
    atomic_write_bytes,
    dominant_newline,
    normalize_newlines,
    payload_encoding,
    read_preserving_format,
    resolve_path,
    text_bom,
)


class PatchFormatError(ValueError):
    def __init__(self, message: str, *, line: int = 0) -> None:
        super().__init__(message)
        self.line = line


@dataclass
class PatchOperation:
    kind: str  # add | update | delete
    path: str
    resolved: Path
    move_to: str = ""
    move_resolved: Path | None = None
    added_lines: list[str] = field(default_factory=list)
    hunks: list[tuple[list[str], list[str]]] = field(default_factory=list)
    before: str = ""
    after: str = ""
    before_bytes: bytes = b""
    after_bytes: bytes = b""
    encoding: str = "utf-8"
    diff: str = ""
    status: str = "planned"
    error: dict[str, Any] | None = None


def _error(code: str, message: str, *, repair_action: str = "", **details: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "code": code,
        "message": message,
        "repair_action": repair_action,
    }
    payload.update(details)
    return payload


def _parse_hunks(lines: list[str], start: int) -> tuple[list[tuple[list[str], list[str]]], int]:
    hunks: list[tuple[list[str], list[str]]] = []
    old: list[str] = []
    new: list[str] = []
    current: list[tuple[str, str]] = []
    index = start
    while index < len(lines):
        line = lines[index]
        if line.startswith("*** "):
            break
        if line.startswith("@@"):
            if current:
                for prefix, text in current:
                    if prefix in {" ", "-"}:
                        old.append(text)
                    if prefix in {" ", "+"}:
                        new.append(text)
                hunks.append((old, new))
                old, new, current = [], [], []
            index += 1
            continue
        if line == "":
            # A blank line inside a hunk is a context line with empty content.
            current.append((" ", ""))
            index += 1
            continue
        prefix = line[0]
        if prefix not in {" ", "-", "+"}:
            raise PatchFormatError(f"补丁行前缀无效：{line[:1]!r}", line=index + 1)
        current.append((prefix, line[1:]))
        index += 1
    if current:
        for prefix, text in current:
            if prefix in {" ", "-"}:
                old.append(text)
            if prefix in {" ", "+"}:
                new.append(text)
        hunks.append((old, new))
    return hunks, index


def parse_patch(patch_text: str) -> list[PatchOperation]:
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise PatchFormatError("patch_text 不能为空")
    lines = patch_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or lines[0].strip() != "*** Begin Patch":
        raise PatchFormatError("补丁必须以 *** Begin Patch 开始", line=1)
    if lines[-1].strip() != "*** End Patch":
        raise PatchFormatError("补丁必须以 *** End Patch 结束", line=len(lines))
    index = 1
    operations: list[PatchOperation] = []
    while index < len(lines) - 1:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: "):].strip()
            if not path:
                raise PatchFormatError("Add File 缺少路径", line=index + 1)
            index += 1
            added: list[str] = []
            while index < len(lines) - 1 and not lines[index].startswith("*** "):
                content_line = lines[index]
                if content_line.startswith("+"):
                    added.append(content_line[1:])
                elif content_line == "":
                    added.append("")
                else:
                    raise PatchFormatError("Add File 内容行必须以 + 开头", line=index + 1)
                index += 1
            operations.append(PatchOperation(kind="add", path=path, resolved=Path(), added_lines=added))
        elif line.startswith("*** Delete File: "):
            path = line[len("*** Delete File: "):].strip()
            if not path:
                raise PatchFormatError("Delete File 缺少路径", line=index + 1)
            operations.append(PatchOperation(kind="delete", path=path, resolved=Path()))
            index += 1
        elif line.startswith("*** Update File: "):
            path = line[len("*** Update File: "):].strip()
            if not path:
                raise PatchFormatError("Update File 缺少路径", line=index + 1)
            index += 1
            move_to = ""
            if index < len(lines) - 1 and lines[index].startswith("*** Move to: "):
                move_to = lines[index][len("*** Move to: "):].strip()
                index += 1
            hunks, index = _parse_hunks(lines, index)
            if (not move_to and index < len(lines) - 1
                    and lines[index].startswith("*** Move to: ")):
                move_to = lines[index][len("*** Move to: "):].strip()
                index += 1
            operations.append(PatchOperation(
                kind="update", path=path, resolved=Path(), move_to=move_to, hunks=hunks,
            ))
        else:
            raise PatchFormatError(f"未知补丁指令：{line[:80]}", line=index + 1)
    if not operations:
        raise PatchFormatError("补丁不包含任何文件操作")
    return operations


def _apply_hunks(original: str, hunks: list[tuple[list[str], list[str]]]) -> tuple[str, dict[str, Any] | None]:
    if not hunks:
        return original, None
    newline = dominant_newline(original)
    had_trailing = original.endswith(("\n", "\r"))
    lines = original.splitlines()
    cursor = 0
    new_lines: list[str] = []
    for hunk_index, (old_lines, new_lines) in enumerate(hunks, 1):
        if not old_lines:
            lines.extend(new_lines)
            cursor = len(lines)
            continue
        found = -1
        for candidate in range(cursor, len(lines) - len(old_lines) + 1):
            if lines[candidate:candidate + len(old_lines)] == old_lines:
                found = candidate
                break
        if found < 0:
            return original, _error(
                "hunk_not_found",
                f"第 {hunk_index} 个补丁块未找到匹配上下文",
                repair_action="read_file_and_update_patch_context",
            )
        lines[found:found + len(old_lines)] = new_lines
        cursor = found + len(new_lines)
    updated = newline.join(lines)
    if had_trailing or (new_lines and not original):
        updated += newline
    return updated, None


def _encode_like(original_text: str, original_bytes: bytes, encoding: str, new_text: str) -> bytes:
    marker, _ = text_bom(original_bytes, encoding)
    return marker + new_text.encode(payload_encoding(encoding or "utf-8"))


def _unified_diff(before: str, after: str, path: str, *, action: str, move_to: str = "") -> str:
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    fromfile = "/dev/null" if action == "add" else path
    tofile = "/dev/null" if action == "delete" else (move_to or path)
    return "".join(difflib.unified_diff(before_lines, after_lines, fromfile=fromfile, tofile=tofile))


def preflight_patch(
    patch_text: str,
    *,
    root: Path,
    expected_files: dict[str, str] | None = None,
) -> tuple[list[PatchOperation], dict[str, Any] | None]:
    try:
        operations = parse_patch(patch_text)
    except PatchFormatError as error:
        return [], _error(
            "invalid_patch",
            str(error),
            repair_action="fix_patch_format",
            line=error.line,
        )
    expected = expected_files or {}
    if not isinstance(expected, dict):
        return [], _error("invalid_expected_files", "expected_files 必须是对象", repair_action="fix_expected_files")
    for op in operations:
        try:
            op.resolved = resolve_path(op.path, root)
            if op.move_to:
                op.move_resolved = resolve_path(op.move_to, root)
        except ValueError as error:
            return operations, _error(
                "invalid_path", str(error), repair_action="choose_valid_path", path=op.path,
            )
    # Validate expected hashes against the pre-change state before any write.
    for raw_path, expected_hash in expected.items():
        try:
            resolved = resolve_path(str(raw_path), root)
        except ValueError as error:
            return operations, _error(
                "invalid_path", str(error), repair_action="choose_valid_path", path=str(raw_path),
            )
        if not resolved.is_file():
            return operations, _error(
                "stale_file",
                f"expected_files 中的文件不存在：{raw_path}",
                repair_action="reread_then_retry",
                path=str(raw_path),
            )
        actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if str(expected_hash).strip().casefold() != actual:
            return operations, _error(
                "stale_file",
                f"文件已变化，expected_files 哈希不匹配：{raw_path}",
                repair_action="reread_then_retry",
                path=str(raw_path),
                current_sha256=actual,
            )
    # Simulate all operations in memory, tracking planned content per path.
    virtual: dict[Path, str] = {}
    encodings: dict[Path, tuple[str, bytes]] = {}

    def current(path: Path) -> tuple[bool, str]:
        if path in virtual:
            return True, virtual[path]
        if path.is_file():
            text, encoding, raw = read_preserving_format(path, "")
            encodings[path] = (encoding, raw)
            return True, text
        return False, ""

    for op in operations:
        exists, before = current(op.resolved)
        if op.kind == "add":
            if exists:
                op.status, op.error = "rejected", _error(
                    "file_exists", f"目标文件已存在：{op.path}", repair_action="use_update_file_or_delete_first",
                )
                continue
            after = "\n".join(op.added_lines)
            if op.added_lines:
                after += "\n"
            op.before, op.after = "", after
            op.before_bytes, op.after_bytes = b"", after.encode("utf-8")
            op.encoding = "utf-8"
            op.diff = _unified_diff("", after, op.path, action="add")
            virtual[op.resolved] = after
        elif op.kind == "delete":
            if not exists:
                op.status, op.error = "rejected", _error(
                    "not_found", f"文件不存在：{op.path}", repair_action="check_path",
                )
                continue
            op.before, op.after = before, ""
            if op.resolved in virtual:
                op.encoding = "utf-8"
                op.before_bytes = before.encode("utf-8")
            else:
                op.before_bytes = op.resolved.read_bytes()
                op.encoding, _ = encodings.get(op.resolved, ("utf-8", b""))
            op.after_bytes = b""
            op.diff = _unified_diff(before, "", op.path, action="delete")
            virtual.pop(op.resolved, None)
        else:
            if not exists:
                op.status, op.error = "rejected", _error(
                    "not_found", f"文件不存在：{op.path}", repair_action="check_path",
                )
                continue
            after, hunk_error = _apply_hunks(before, op.hunks)
            if hunk_error is not None:
                op.status, op.error = "rejected", hunk_error
                continue
            op.before, op.after = before, after
            encoding, raw = encodings.get(op.resolved, ("utf-8", before.encode("utf-8")))
            op.encoding = encoding
            op.before_bytes = raw
            op.after_bytes = _encode_like(before, raw, encoding, after)
            if op.move_to:
                if op.move_resolved is None:
                    op.status, op.error = "rejected", _error("invalid_path", "Move to 路径无效")
                    continue
                if op.move_resolved.exists():
                    op.status, op.error = "rejected", _error(
                        "dst_exists", f"移动目标已存在：{op.move_to}", repair_action="choose_new_dst_path",
                    )
                    continue
                op.diff = _unified_diff(before, after, op.path, action="update", move_to=op.move_to)
                virtual.pop(op.resolved, None)
                virtual[op.move_resolved] = after
            else:
                op.diff = _unified_diff(before, after, op.path, action="update")
                virtual[op.resolved] = after
    failed = [op for op in operations if op.error is not None]
    if failed:
        return operations, _error(
            "patch_preflight_failed",
            f"补丁预检失败：{len(failed)} 个文件未通过，未写入任何文件",
            repair_action="fix_patch_and_retry",
            files=[{
                "path": op.path,
                "action": op.kind,
                "status": "rejected",
                "error": op.error,
                "diff": op.diff,
            } for op in operations],
        )
    return operations, None


def execute_patch(
    operations: list[PatchOperation],
    *,
    root: Path,
) -> dict[str, Any]:
    from store.runtime.bindings import manual_change
    from store.runtime.contracts import StoreError

    files: list[dict[str, Any]] = []
    targets: list[Path] = []
    for op in operations:
        targets.append(op.resolved)
        if op.move_resolved is not None:
            targets.append(op.move_resolved)
    applied_count = 0
    failed = False
    try:
        with manual_change(root, *targets):
            for op in operations:
                entry: dict[str, Any] = {
                    "path": op.path,
                    "action": op.kind,
                    "diff": op.diff,
                }
                if op.move_to:
                    entry["dst_path"] = op.move_to
                if op.status == "rejected" or failed:
                    entry["status"] = "rejected" if op.status == "rejected" else "skipped"
                    entry["error"] = op.error or _error(
                        "previous_file_failed", "前序文件写入失败，本文件未执行", repair_action="inspect_patch_result",
                    )
                    files.append(entry)
                    continue
                try:
                    if op.kind == "add":
                        op.resolved.parent.mkdir(parents=True, exist_ok=True)
                        atomic_write_bytes(op.resolved, op.after_bytes)
                    elif op.kind == "delete":
                        op.resolved.unlink()
                    else:
                        if op.move_to and op.move_resolved is not None:
                            op.move_resolved.parent.mkdir(parents=True, exist_ok=True)
                            op.resolved.write_bytes(op.after_bytes)
                            import shutil

                            shutil.move(str(op.resolved), str(op.move_resolved))
                        else:
                            op.resolved.parent.mkdir(parents=True, exist_ok=True)
                            atomic_write_bytes(op.resolved, op.after_bytes)
                except OSError as error:
                    failed = True
                    op.status = "failed"
                    op.error = _error(
                        "write_failed",
                        f"写入失败：{error}",
                        repair_action="inspect_files_before_retry",
                        exception_type=type(error).__name__,
                    )
                    entry["status"] = "failed"
                    entry["error"] = op.error
                else:
                    op.status = "applied"
                    applied_count += 1
                    entry["status"] = "applied"
                files.append(entry)
    except StoreError as error:
        return {
            "ok": False,
            "preflight_ok": True,
            "atomic": False,
            "partial": False,
            "applied_count": 0,
            "failed_count": len(operations),
            "files": [
                {
                    "path": op.path,
                    "action": op.kind,
                    "status": "failed",
                    "diff": op.diff,
                    "error": _error(
                        "store_conflict",
                        str(error),
                        repair_action="refresh_workspace_and_retry",
                    ),
                }
                for op in operations
            ],
            "error": _error(
                "store_conflict",
                str(error),
                repair_action="refresh_workspace_and_retry",
            ),
        }
    failed_count = len(operations) - applied_count
    result: dict[str, Any] = {
        "ok": failed_count == 0,
        "preflight_ok": True,
        "atomic": False,
        "partial": 0 < applied_count < len(operations),
        "applied_count": applied_count,
        "failed_count": failed_count,
        "files": files,
        "diff": "".join(item.get("diff") or "" for item in files),
    }
    if failed_count:
        result["error"] = _error(
            "patch_apply_failed",
            f"补丁已部分或全部失败：成功 {applied_count}，失败 {failed_count}；未回滚已写入文件",
            repair_action="inspect_files_before_retry",
        )
    return result
