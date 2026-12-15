"""Default HTTP client identity for this installation, independent of wire protocol versions."""
from __future__ import annotations

from functools import cache
import json
import logging
from pathlib import Path
import re


@cache
def user_agent() -> str:
    path = Path(__file__).resolve().parents[1] / "version.json"
    try:
        manifest = json.loads(path.read_bytes())
        version = manifest.get("version") if isinstance(manifest, dict) else None
        if isinstance(version, str) and re.fullmatch(r"[0-9]+(?:[.][0-9]+)*", version):
            return f"kemo-agent/{version}"
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("读取框架版本失败：%s", type(exc).__name__)
        return "kemo-agent"
    logging.getLogger(__name__).warning("框架版本无效，请检查 version.json")
    return "kemo-agent"
