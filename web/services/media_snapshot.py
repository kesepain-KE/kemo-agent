"""Short-lived, receipt-verified files for native preview, download and HTTP Range."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any

from web.errors import NotFoundError, WebServiceError

_MAX_BYTES = 1024 * 1024 * 1024
_MAX_ITEMS = 24
_IDLE_SECONDS = 90
_LOCK = threading.Lock()
_BUILD = (threading.Lock(), threading.Lock())
_CACHE: OrderedDict[tuple, MediaSnapshot] = OrderedDict()
_timer: threading.Timer | None = None


def _version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


class MediaSnapshot(os.PathLike[str]):
    """FileResponse holds this lease even when the cache evicts an active stream."""

    def __init__(self, source: Path, size: int, checksum: str, original: os.stat_result):
        directory = tempfile.TemporaryDirectory(prefix="kemo-native-preview-")
        cleanup = weakref.finalize(self, directory.cleanup)
        self.path = Path(directory.name) / source.name
        self.size = size
        try:
            digest = hashlib.sha256()
            with source.open("rb") as stream, self.path.open("xb") as output:
                # Windows stat and fstat may use different ctime fields. Compare
                # file identity across APIs, and version only between path stats.
                if not os.path.samestat(original, os.fstat(stream.fileno())):
                    raise NotFoundError("原件在打开时被替换")
                remaining = size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise NotFoundError("原件在读取中发生变化")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    output.write(chunk)
                if digest.hexdigest() != checksum or _version(source.stat()) != _version(original):
                    raise NotFoundError("原件与装载记录不一致")
            self.version = _version(self.path.stat())
            self.used = time.monotonic()
        except BaseException:
            cleanup()
            raise

    def __fspath__(self) -> str:
        return str(self.path)

    __str__ = __fspath__


def _expire() -> None:
    global _timer
    with _LOCK:
        _timer = None
        while _CACHE:
            delay = next(iter(_CACHE.values())).used + _IDLE_SECONDS - time.monotonic()
            if delay > 0:
                _schedule(delay)
                break
            _CACHE.popitem(last=False)


def _schedule(delay: float) -> None:
    global _timer
    if _timer is None:
        _timer = threading.Timer(delay, _expire)
        _timer.daemon = True
        _timer.start()


def verified_snapshot(path: Path, asset: dict[str, Any]) -> MediaSnapshot:
    # Serialize concurrent first ranges for one asset, not all ongoing streams.
    with _BUILD[hash(path) % len(_BUILD)]:
        try:
            info = path.stat()
            if info.st_nlink != 1 or info.st_size != asset["size"] or info.st_size > _MAX_BYTES:
                raise NotFoundError("原媒体文件不可用")
            version = _version(info)
            key = (path, asset["asset_id"], asset["checksum_sha256"], version)
            with _LOCK:
                cached = _CACHE.pop(key, None)
                if (cached and time.monotonic() - cached.used < _IDLE_SECONDS
                        and cached.path.is_file() and _version(cached.path.stat()) == cached.version):
                    cached.used = time.monotonic()
                    _CACHE[key] = cached
                    return cached
            snapshot = MediaSnapshot(path, info.st_size, asset["checksum_sha256"], info)
        except (FileNotFoundError, PermissionError) as exc:
            raise NotFoundError("原媒体文件不可用") from exc
        except OSError as exc:
            raise WebServiceError("无法创建原件预览快照，请检查临时目录和可用空间") from exc
        with _LOCK:
            _CACHE[key] = snapshot
            while len(_CACHE) > _MAX_ITEMS or sum(item.size for item in _CACHE.values()) > _MAX_BYTES:
                _CACHE.popitem(last=False)
            _schedule(_IDLE_SECONDS)
        return snapshot
