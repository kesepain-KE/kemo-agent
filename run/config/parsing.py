"""Configuration file decoding, environment loading and validation errors."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml

from run.infra import cached_read_text


class ConfigError(RuntimeError):
    """Configuration is missing or malformed."""


class _ConfigYamlLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # pyright: ignore[reportGeneralTypeIssues]
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ConfigError("YAML 配置键必须是字符串且不能重复")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _parse_yaml_mapping(text: str, path: Path, *, allow_empty: bool = False) -> dict[str, Any]:
    try:
        value = yaml.load(text, Loader=_ConfigYamlLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f"第 {mark.line + 1} 行、第 {mark.column + 1} 列" if mark else "语法错误"
        raise ConfigError(f"配置文件 YAML 无效：{path}（{location}）") from None
    if value is None and allow_empty:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"配置文件根节点必须是映射：{path}")
    return value


def dotenv_values(
    path: Path,
    *,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    max_value_chars: int | None = None,
    duplicate_policy: str = "last",
    case_insensitive_names: bool = False,
) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` entries without mutating the process.

    Keeping parsing separate from installation lets isolated module processes
    consume their own private ``.env`` without changing the Web process or a
    concurrently running module's environment.
    """

    if duplicate_policy not in {"first", "last", "error"}:
        raise ValueError("duplicate_policy 必须是 first、last 或 error")

    try:
        if max_bytes is None:
            text = path.read_text("utf-8-sig")
        else:
            if max_bytes <= 0:
                raise ValueError("max_bytes 必须大于 0")
            with path.open("rb") as handle:
                raw = handle.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ConfigError(f"环境变量文件超过 {max_bytes} 字节上限：{path}")
            text = raw.decode("utf-8-sig")
    except FileNotFoundError:
        return {}
    except ConfigError:
        raise
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"环境变量文件不可读：{path}（{exc}）") from exc

    values: dict[str, str] = {}
    stored_names: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not name or not name.replace("_", "a").isalnum() or name[0].isdigit():
            raise ConfigError(f".env 第 {line_number} 行格式无效")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'\"', "'"}:
            value = value[1:-1]
        if "\x00" in value:
            raise ConfigError(f".env 第 {line_number} 行包含空字符")
        if max_value_chars is not None and len(value) > max_value_chars:
            raise ConfigError(
                f".env 第 {line_number} 行的值超过 {max_value_chars} 字符上限"
            )
        identity = name.casefold() if case_insensitive_names else name
        previous_name = stored_names.get(identity)
        if previous_name is not None:
            if duplicate_policy == "error":
                raise ConfigError(f".env 第 {line_number} 行重复定义变量 {name}")
            if duplicate_policy == "first":
                continue
            if previous_name != name:
                values.pop(previous_name, None)
        elif max_entries is not None and len(values) >= max_entries:
            raise ConfigError(f".env 变量数量超过 {max_entries} 项上限")
        stored_names[identity] = name
        values[name] = value
    return values


def load_kemo_yaml(path: Path, *, override: bool = False) -> None:
    """Load root environment settings from a YAML mapping."""
    try:
        text = path.read_text("utf-8-sig")
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"kemo.yaml 无法读取：{path}") from exc
    values = _parse_yaml_mapping(text, path, allow_empty=True)

    normalized_names: set[str] = set()
    environment: dict[str, str] = {}
    for name, value in values.items():
        if (
            not isinstance(name, str)
            or not name
            or not name.replace("_", "a").isalnum()
            or name[0].isdigit()
        ):
            raise ConfigError(f"kemo.yaml 包含无效环境变量名：{name!r}")
        identity = name.casefold() if os.name == "nt" else name
        if identity in normalized_names:
            raise ConfigError(f"kemo.yaml 包含重复环境变量：{name}")
        normalized_names.add(identity)
        if value is None:
            text = ""
        elif isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            text = str(value)
        else:
            raise ConfigError(f"kemo.yaml 环境变量值必须是标量：{name}")
        if "\x00" in text:
            raise ConfigError(f"kemo.yaml 环境变量包含空字符：{name}")
        environment[name] = text
    for name, text in environment.items():
        if override or name not in os.environ:
            os.environ[name] = text


def read_json_object(path: Path, *, allow_empty: bool = False) -> dict[str, Any]:
    try:
        text = cached_read_text(path, "utf-8")
    except FileNotFoundError:
        if allow_empty:
            return {}
        raise ConfigError(f"配置文件不存在：{path}") from None
    if not text.strip():
        if allow_empty:
            return {}
        raise ConfigError(f"配置文件为空：{path}")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件 JSON 无效：{path}（{exc}）") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"配置文件根节点必须是对象：{path}")
    return value


def read_yaml_object(path: Path, *, allow_empty: bool = False) -> dict[str, Any]:
    try:
        text = cached_read_text(path, "utf-8")
    except FileNotFoundError:
        if allow_empty:
            return {}
        raise ConfigError(f"配置文件不存在：{path}") from None
    if not text.strip():
        if allow_empty:
            return {}
        raise ConfigError(f"配置文件为空：{path}")
    return _parse_yaml_mapping(text, path, allow_empty=allow_empty)
