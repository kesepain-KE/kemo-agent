"""文件操作工具 — 读写、编辑、搜索、校验和目录操作。kemo-agent 原生插件。"""

import errno
import fnmatch
import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from plugins.file.text_editing import (
    byte_limit as _byte_limit,
    is_same_or_child as _is_same_or_child,
    read_with_encoding_bytes as _read_with_encoding_bytes,
    result as _result,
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


def _run_list_dir(
    path: str,
    offset: int = 0,
    limit: int = _DEFAULT_DIR_PAGE_SIZE,
    include_hidden: bool = True,
    **_kw: Any,
) -> dict[str, Any]:
    p = Path(path)
    if not p.is_dir():
        raise NotADirectoryError(f"不是目录: {path}")
    entries: list[dict[str, Any]] = []
    for item in sorted(
        p.iterdir(), key=lambda value: (not value.is_dir(), str(value).casefold())
    ):
        if not include_hidden and item.name.startswith("."):
            continue
        entries.append(
            {
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            }
        )
    page_offset = max(0, int(offset))
    page_limit = min(max(1, int(limit or _DEFAULT_DIR_PAGE_SIZE)), _MAX_DIR_PAGE_SIZE)
    total = len(entries)
    page = entries[page_offset : page_offset + page_limit]
    next_offset = page_offset + len(page)
    has_more = next_offset < total
    return _result(
        True,
        action="list_dir",
        path=path,
        total=total,
        count=total,
        returned=len(page),
        offset=page_offset,
        limit=page_limit,
        next_offset=next_offset if has_more else None,
        has_more=has_more,
        entries=page,
    )


def _run_tree_dir(
    path: str,
    max_depth: int = 2,
    max_entries: int = 200,
    offset: int = 0,
    limit: int = 0,
    include_hidden: bool = False,
    **_kw: Any,
) -> dict[str, Any]:
    p = Path(path)
    if not p.is_dir():
        raise NotADirectoryError(f"不是目录: {path}")
    page_limit = min(
        max(1, int(limit or max_entries or _DEFAULT_DIR_PAGE_SIZE)),
        _MAX_DIR_PAGE_SIZE,
    )
    page_offset = max(0, int(offset))
    max_depth = min(max(0, max_depth), 50)
    all_items: list[dict[str, Any]] = []
    for root, dirs, files in os.walk(str(p)):
        relative = Path(root).relative_to(p)
        depth = len(relative.parts) if relative != Path(".") else 0
        if depth > max_depth:
            dirs.clear()
            continue
        dirs[:] = sorted(
            directory
            for directory in dirs
            if include_hidden or not directory.startswith(".")
        )
        if not include_hidden:
            dirs[:] = [directory for directory in dirs if directory not in _SKIP_DIRS]
        prefix = "  " * depth + ("└─ " if depth > 0 else "")
        if relative != Path("."):
            all_items.append(
                {
                    "path": relative.as_posix(),
                    "name": relative.name,
                    "type": "dir",
                    "depth": depth,
                    "display": f"{prefix}{relative.name}/",
                }
            )
        for filename in sorted(
            filename
            for filename in files
            if include_hidden or not filename.startswith(".")
        ):
            relative_path = (
                (relative / filename) if relative != Path(".") else Path(filename)
            )
            all_items.append(
                {
                    "path": relative_path.as_posix(),
                    "name": filename,
                    "type": "file",
                    "depth": depth + 1,
                    "display": f"{'  ' * (depth + 1)}{filename}",
                }
            )
    total = len(all_items)
    items = all_items[page_offset : page_offset + page_limit]
    next_offset = page_offset + len(items)
    has_more = next_offset < total
    lines = [str(item["display"]) for item in items]
    if has_more:
        lines.append(f"…(还有 {total - next_offset} 项；下一页 offset={next_offset})")
    return _result(
        True,
        action="tree_dir",
        path=path,
        total=total,
        count=len(items),
        entries=len(items),
        returned=len(items),
        offset=page_offset,
        limit=page_limit,
        next_offset=next_offset if has_more else None,
        has_more=has_more,
        truncated=has_more,
        tree="\n".join(lines),
        items=items,
    )


def _run_exists(path: str, **_kw: Any) -> dict[str, Any]:
    p = Path(path)
    if p.exists():
        return _result(
            True, path=path, exists=True, type="dir" if p.is_dir() else "file"
        )
    return _result(True, path=path, exists=False, type=None)


def _run_stat(path: str, **_kw: Any) -> dict[str, Any]:
    p = Path(path)
    stat = p.stat()
    return _result(
        True,
        path=path,
        type="dir" if p.is_dir() else "file",
        size=stat.st_size,
        created=stat.st_ctime,
        modified=stat.st_mtime,
    )


# ── 搜索与校验 ────────────────────────────────────────────────────


def _search_result(
    path: str,
    query: str,
    results: list[dict[str, Any]],
    skipped_large: list[str],
    skipped_errors: list[dict[str, str]],
    truncated: bool,
) -> dict[str, Any]:
    return _result(
        True,
        path=path,
        query=query,
        results=results,
        count=len(results),
        skipped_large=skipped_large,
        skipped_errors=skipped_errors,
        truncated=truncated,
        complete=not truncated and not skipped_large and not skipped_errors,
    )


def _search_error(path: str, stage: str, error: BaseException) -> dict[str, str]:
    return {
        "path": path,
        "stage": stage,
        "error_type": type(error).__name__,
    }


def _run_search(
    path: str,
    query: str = "",
    mode: str = "content",
    file_glob: str = "",
    max_results: int = 50,
    context_lines: int = 0,
    regex: bool = False,
    include_hidden: bool = False,
    max_file_bytes: int = 0,
    encoding: str = "",
    **_kw: Any,
) -> dict[str, Any]:
    if mode not in {"name", "content"}:
        return _result(
            False,
            path=path,
            action="search",
            query=query,
            results=[],
            count=0,
            skipped_large=[],
            skipped_errors=[],
            truncated=False,
            complete=False,
            error=(
                f"mode 只接受 name / content；旧值 file、name 对应 name，"
                f"旧值 text、content、code 对应 content。收到：{mode}"
            ),
        )
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"搜索路径不存在: {path}")
    base = p if p.is_dir() else p.parent
    max_results = min(max(1, max_results), 5000)
    context_lines = min(max(0, context_lines), 100)
    skipped_large: list[str] = []
    skipped_errors: list[dict[str, str]] = []
    results: list[dict[str, Any]] = []
    walk_root = p if p.is_dir() else p.parent

    def walk_error(error: OSError) -> None:
        filename = getattr(error, "filename", None)
        raw_path = str(filename) if filename else str(walk_root)
        try:
            relative = str(Path(raw_path).relative_to(base))
        except ValueError:
            relative = raw_path
        skipped_errors.append(_search_error(relative, "walk", error))

    if mode == "name":
        pattern = query.replace("*", ".*").replace("?", ".") if not regex else query
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error:
            compiled = re.compile(re.escape(query), re.IGNORECASE)
        for root, dirs, files in os.walk(str(walk_root), onerror=walk_error):
            if not include_hidden:
                dirs[:] = [
                    directory
                    for directory in dirs
                    if not directory.startswith(".") and directory not in _SKIP_DIRS
                ]
                files = [filename for filename in files if not filename.startswith(".")]
            for filename in files + dirs:
                candidate = Path(root) / filename
                if p.is_file() and candidate != p:
                    continue
                if file_glob and not fnmatch.fnmatch(filename, file_glob):
                    continue
                if compiled.search(filename):
                    results.append(
                        {
                            "path": str(candidate.relative_to(base)),
                            "type": "dir" if candidate.is_dir() else "file",
                        }
                    )
                    if len(results) >= max_results:
                        return _search_result(
                            path, query, results, skipped_large, skipped_errors, True
                        )
        return _search_result(
            path, query, results, skipped_large, skipped_errors, False
        )

    try:
        pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
    except re.error as error:
        raise ValueError(f"搜索正则无效: {error}") from error
    search_limit = _byte_limit(max_file_bytes, _DEFAULT_SEARCH_FILE_MAX_BYTES)

    for root, dirs, files in os.walk(str(walk_root), onerror=walk_error):
        if not include_hidden:
            dirs[:] = [
                directory
                for directory in dirs
                if not directory.startswith(".") and directory not in _SKIP_DIRS
            ]
            files = [filename for filename in files if not filename.startswith(".")]
        for filename in sorted(files):
            candidate = Path(root) / filename
            if p.is_file() and candidate != p:
                continue
            if file_glob and not fnmatch.fnmatch(filename, file_glob):
                continue
            if candidate.suffix.casefold() in _BINARY_EXTENSIONS:
                continue
            relative = str(candidate.relative_to(base))
            try:
                size = candidate.stat().st_size
            except OSError as error:
                skipped_errors.append(_search_error(relative, "stat", error))
                continue
            if size > search_limit:
                skipped_large.append(relative)
                continue
            try:
                raw = candidate.read_bytes()
            except OSError as error:
                skipped_errors.append(_search_error(relative, "read", error))
                continue
            try:
                text, _ = _read_with_encoding_bytes(
                    raw, encoding, replace=False
                )
            except (OSError, ValueError) as error:
                skipped_errors.append(_search_error(relative, "decode", error))
                continue
            lines = text.splitlines()
            for line_number, line_text in enumerate(lines, 1):
                if not pattern.search(line_text):
                    continue
                entry: dict[str, Any] = {
                    "path": relative,
                    "line": line_number,
                    "text": line_text.strip(),
                }
                if context_lines:
                    context_start = max(0, line_number - 1 - context_lines)
                    context_end = min(len(lines), line_number + context_lines)
                    entry["context"] = lines[context_start:context_end]
                results.append(entry)
                if len(results) >= max_results:
                    return _search_result(
                        path, query, results, skipped_large, skipped_errors, True
                    )
    return _search_result(
        path, query, results, skipped_large, skipped_errors, False
    )


def _run_hash(path: str, algorithm: str = "sha256", **_kw: Any) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    normalized = algorithm.casefold().replace("-", "")
    if normalized not in {"md5", "sha1", "sha256"}:
        raise ValueError(f"不支持的哈希算法: {algorithm}，可选: md5, sha1, sha256")
    digest = hashlib.new(normalized)
    with p.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8192), b""):
            digest.update(chunk)
    return _result(True, path=path, algorithm=normalized, hash=digest.hexdigest())


# ── 复制/移动 ─────────────────────────────────────────────────────


def _run_copy(
    path: str,
    dst_path: str = "",
    overwrite: bool = False,
    recursive: bool = False,
    **_kw: Any,
) -> dict[str, Any]:
    if not dst_path:
        raise ValueError("copy 需要 dst_path")
    source = Path(path)
    destination = Path(dst_path)
    if not source.exists():
        raise FileNotFoundError(f"源不存在: {path}")
    if destination == source:
        raise ValueError("源路径与目标路径不能相同")
    if source.is_dir() and _is_same_or_child(destination, source):
        raise ValueError("不能将目录复制到自身或自身子目录")
    if source.is_dir():
        if not recursive:
            raise IsADirectoryError(
                f"源是目录，如需递归复制请设置 recursive=true: {path}"
            )
        if destination.exists() and not overwrite:
            raise FileExistsError(f"目标已存在: {dst_path}")
        if destination.exists() and not destination.is_dir():
            raise NotADirectoryError(f"目标路径是文件但源是目录: {dst_path}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination, dirs_exist_ok=overwrite)
        return _result(True, path=path, dst_path=dst_path, type="dir", recursive=True)
    if destination.exists() and not overwrite:
        raise FileExistsError(f"目标已存在: {dst_path}")
    if destination.is_dir():
        raise IsADirectoryError(f"目标路径是目录但源是文件: {dst_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination, follow_symlinks=False)
    return _result(True, path=path, dst_path=dst_path, type="file", recursive=False)


def _move_with_backup(source: Path, destination: Path) -> str:
    # Windows cannot atomically replace an existing directory. Cross-volume
    # file moves likewise need a recoverable destination until the move succeeds.
    work = Path(tempfile.mkdtemp(prefix=".kemo-move-", dir=destination.parent))
    backup = work / "previous"
    try:
        os.replace(destination, backup)
    except OSError:
        work.rmdir()
        raise

    try:
        shutil.move(str(source), str(destination))
    except OSError as error:
        partial = work / "incomplete"
        try:
            if destination.exists():
                os.replace(destination, partial)
            os.replace(backup, destination)
        except OSError as restore_error:
            raise OSError(
                f"移动失败且无法恢复原目标：{error}；{restore_error}。原目标备份：{backup}"
            ) from restore_error
        if partial.exists():
            raise OSError(f"移动失败，原目标已恢复；未完成的数据保留在 {partial}：{error}") from error
        work.rmdir()
        raise

    try:
        shutil.rmtree(work)
    except OSError as error:
        return f"移动已完成，但无法清理原目标备份 {work}：{error}"
    return ""


def _run_move(
    path: str, dst_path: str = "", overwrite: bool = False, **_kw: Any
) -> dict[str, Any]:
    if not dst_path:
        raise ValueError("move 需要 dst_path")
    source = Path(path)
    destination = Path(dst_path)
    if not source.exists():
        raise FileNotFoundError(f"源不存在: {path}")
    if destination == source:
        raise ValueError("源路径与目标路径不能相同")
    source_is_dir = source.is_dir()
    if source_is_dir and _is_same_or_child(destination, source):
        raise ValueError("不能将目录移动到自身或自身子目录")
    if destination.exists() and not overwrite:
        raise FileExistsError(f"目标已存在: {dst_path}")
    if destination.exists() and destination.is_dir() != source_is_dir:
        source_type = "目录" if source_is_dir else "文件"
        destination_type = "目录" if destination.is_dir() else "文件"
        raise IsADirectoryError(
            f"源是{source_type}但目标是{destination_type}: {dst_path}"
        )
    if (
        source_is_dir
        and destination.exists()
        and _is_same_or_child(source, destination)
    ):
        raise ValueError("不能覆盖源目录的父目录")
    destination.parent.mkdir(parents=True, exist_ok=True)
    response = _result(
        True, path=path, dst_path=dst_path, type="dir" if source_is_dir else "file"
    )
    if not destination.exists():
        shutil.move(str(source), str(destination))
        return response
    if not source_is_dir:
        try:
            os.replace(source, destination)
            return response
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
    warning = _move_with_backup(source, destination)
    if warning:
        response["warning"] = warning
    return response


# ── 创建/删除 ─────────────────────────────────────────────────────


def _run_make_dir(path: str, parents: bool = True, **_kw: Any) -> dict[str, Any]:
    p = Path(path)
    p.mkdir(parents=parents, exist_ok=True)
    return _result(True, path=path, created=True)


def _run_delete(path: str, **_kw: Any) -> dict[str, Any]:
    p = Path(path)
    if p.is_dir():
        raise IsADirectoryError(
            f"delete 只能删除文件，不可删除目录: {path}。如需删除目录，请使用 shell 工具执行对应的系统命令"
        )
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    p.unlink()
    return _result(True, path=path, deleted=True)
