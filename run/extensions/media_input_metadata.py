"""UI projections of validated native media; never expose arbitrary local paths."""
from pathlib import Path
from typing import Any

from run.extensions.attachments import (
    AttachmentError, history_attachment_descriptors, local_asset_id, _is_link_or_junction, _media_kind_and_mime,
)
from run.extensions.media_input_request import checked_media_path
from run.extensions.media_input_request import MAX_RUN_MEDIA_ITEMS


def native_preview_mime(path: Path) -> str | None:
    """Use the same media formats as native input; documents use the Web viewer."""
    kind, mime = _media_kind_and_mime(path)
    return mime if kind in {"audio", "video", "image"} else None


def local_preview_path(root: Path, user: str, item: dict[str, Any], paths: list[str]) -> Path | None:
    """Match the original local asset, not just a filename. Hash bytes only on open."""
    checksum = item.get("checksum_sha256")
    if not isinstance(checksum, str) or len(checksum) != 64:
        return None
    for raw_path in paths:
        try:
            path = checked_media_path(root, user, raw_path)
            if item.get("asset_id") != local_asset_id(user, path, checksum):
                continue
            info = path.stat()
            if info.st_nlink == 1 and info.st_size == item.get("size"):
                return path
        except (AttachmentError, OSError, ValueError, RuntimeError):
            continue
    return None


def public_media_assets(values: list[dict[str, Any]], *, root: Path, user: str) -> list[dict[str, Any]]:
    result = []
    for raw in values[:MAX_RUN_MEDIA_ITEMS]:
        projected = history_attachment_descriptors([raw])
        if not projected:
            continue
        item = projected[0]
        item.update(scope="external", relative_path="", available=False)
        path = None
        raw_path = raw.get("path")
        if isinstance(raw_path, str) and raw_path:
            path = Path(raw_path)
            if not path.is_absolute():
                path = root / path
        elif isinstance(raw.get("scope"), str) and raw["scope"] in {"download", "file_upload"} and raw.get("relative_path"):
            path = root / "users" / user / str(raw["scope"]) / str(raw["relative_path"])
        if path is not None:
            try:
                if any(_is_link_or_junction(part) for part in (path, *path.parents)):
                    raise ValueError("linked media")
                path = path.resolve()
                own = (root / "users" / user).resolve()
                for area in ("download", "file_upload"):
                    base = own / area
                    if not path.is_relative_to(base):
                        continue
                    relative = path.relative_to(base).as_posix()
                    if relative == ".":
                        break
                    item.update(scope=area, relative_path=relative)
                    info = path.stat()
                    item["available"] = path.is_file() and info.st_nlink == 1 and info.st_size == item["size"]
                    break
            except (OSError, ValueError):
                pass
        # The Web preview resolves a successful receipt, never a browser-supplied path.
        if item["scope"] == "external" and isinstance(raw_path, str) and raw_path:
            item["available"] = local_preview_path(root, user, item, [raw_path]) is not None
        result.append(item)
    return result
