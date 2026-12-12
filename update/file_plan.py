"""File operations selected by the existing update boards before any writes."""

from __future__ import annotations

import hashlib
import json
import stat
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ._utils import UpdateError, tree_digest, write_bytes_atomic


def regular_path(root: Path, path: Path) -> None:
    for part in (path, *path.parents):
        if part == root:
            return
        if not part.is_relative_to(root):
            break
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UpdateError(f"更新路径不能经过链接：{part}")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise UpdateError(f"更新路径的父级不是目录：{part}")
    raise UpdateError(f"更新路径超出安装目录：{path}")


def file_digest(path: Path) -> str | None:
    if path.is_file():
        return tree_digest(path)
    if path.exists():
        raise UpdateError(f"更新目标不是普通文件：{path}")
    return None


@dataclass(frozen=True)
class FileChange:
    path: str
    before: str | None
    after: str | None
    source: Path | None = None
    content: bytes | None = field(default=None, repr=False)

    @property
    def action(self) -> str:
        return "删除" if self.after is None else "新增" if self.before is None else "更新"


class FilePlan:
    def __init__(self, root: Path):
        self.root = root
        self.changes: dict[str, FileChange] = {}
        self.empty_dirs: set[str] = set()
        self.known: dict[str, str] = {}
        self.merged: set[str] = set()

    def _add(self, path: Path, after: str | None, *, source: Path | None = None,
             content: bytes | None = None) -> bool:
        regular_path(self.root, path)
        before = file_digest(path)
        if before == after:
            return False
        name = path.relative_to(self.root).as_posix()
        change = FileChange(name, before, after, source, content)
        if name in self.changes and self.changes[name] != change:
            raise UpdateError(f"多个更新板块对同一个文件提出不同操作：{name}")
        self.changes[name] = change
        return True

    def copy(self, source: Path, target: Path) -> bool:
        if not source.is_file() or source.is_symlink():
            raise UpdateError(f"更新来源不是普通文件：{source}")
        digest = tree_digest(source)
        changed = self._add(target, digest, source=source)
        self.known[target.relative_to(self.root).as_posix()] = digest
        return changed

    def write(self, path: Path, content: bytes) -> bool:
        return self._add(path, hashlib.sha256(content).hexdigest(), content=content)

    def write_json(self, path: Path, value: dict) -> bool:
        self.merged.add(path.relative_to(self.root).as_posix())
        return self.write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())

    def write_yaml(self, path: Path, value: dict, *, merge: bool = False) -> bool:
        if merge:
            self.merged.add(path.relative_to(self.root).as_posix())
        return self.write(path, yaml.safe_dump(value, allow_unicode=True, sort_keys=False).encode())

    def delete(self, path: Path) -> None:
        self._add(path, None)

    def remove_empty(self, path: Path) -> None:
        regular_path(self.root, path)
        self.empty_dirs.add(path.relative_to(self.root).as_posix())

    def verify(self) -> None:
        for change in self.changes.values():
            path = self.root / change.path
            regular_path(self.root, path)
            if file_digest(path) != change.before:
                raise UpdateError(f"计划已变化：{change.path}；请重新预览和确认。")
            if change.source is not None and (
                change.source.is_symlink() or file_digest(change.source) != change.after
            ):
                raise UpdateError(f"已验证的源码发生变化：{change.path}；请重新检查来源。")

    def apply(self, published: list[str]) -> None:
        self.verify()
        for change in self.changes.values():
            path = self.root / change.path
            if change.source is not None:
                data = change.source.read_bytes()
                if hashlib.sha256(data).hexdigest() != change.after:
                    raise UpdateError(f"源码在执行时发生变化：{change.path}")
                published.append(change.path)
                write_bytes_atomic(path, data, mode=stat.S_IMODE(change.source.stat().st_mode))
            elif change.content is not None:
                published.append(change.path)
                write_bytes_atomic(path, change.content)
            else:
                published.append(change.path)
                path.unlink()
        for name in sorted(self.empty_dirs, key=lambda value: (-value.count("/"), value)):
            path = self.root / name
            regular_path(self.root, path)
            if path.is_dir() and not any(path.iterdir()):
                published.append(name + "/")
                path.rmdir()
