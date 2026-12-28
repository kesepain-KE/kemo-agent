from __future__ import annotations

import ast
import json
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from run.modules import ModuleSpecError, read_manifest, write_manifest
from run.memory import contains_sensitive_credential
from web.services.module_panels import load_module_panel
from plugins._creator_security import (
    is_link as _is_link,
    is_within as _is_within,
    reject_link_components,
)


_ACTIONS = frozenset({"list", "create", "validate"})
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SENSITIVE_NAME_RE = re.compile(
    r"(?i)(?:api_?key|token|password|passwd|secret|cookie|private_?key|验证码|密码|密钥|令牌)"
)
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_BEIJING = ZoneInfo("Asia/Shanghai")
_MAX_EXPLAIN_CHARS = 2_000
_MAX_MARKDOWN_CHARS = 100_000
_MAX_CODE_CHARS = 500_000
_CREATE_FILES = (
    "module.yaml",
    "sense.md",
    "data_update.py",
    "module/panel.json",
    "module/panel.values.json",
    "module/status.json",
    "module/README.md",
)
_PANEL_FILES = ("panel.json", "panel.values.json", "status.json", "README.md")
_BUNDLED_SENSE_TEMPLATE = Path(__file__).resolve().parents[2] / "template" / "sense"


def _bundled_template(name: str) -> str:
    """Use the root Sense skeleton as the single production template source."""

    path = _BUNDLED_SENSE_TEMPLATE / name
    try:
        content = path.read_text("utf-8")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"根目录感知模板不可读：{path}") from exc
    content = content.strip()
    if not content:
        raise RuntimeError(f"根目录感知模板为空：{path}")
    return content


def _reject_link_components(root: Path, target: Path) -> None:
    reject_link_components(root, target, label="感知模块")


def _validate_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("感知模块名必须是字符串")
    name = value.strip()
    if not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"感知模块名无效：{name!r}。必须以字母开头，仅含字母、数字、下划线或连字符，最长 64 字符"
        )
    return name


def _required_text(value: Any, field: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"create 需要非空 {field}")
    text = value.strip()
    if len(text) > max_chars:
        raise ValueError(f"{field} 超过最大长度 {max_chars}")
    if contains_sensitive_credential(text):
        raise ValueError(f"{field} 包含疑似敏感凭据，请改用环境变量读取")
    return text


def _target_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _literal_secret(value: ast.AST | None) -> bool:
    return isinstance(value, ast.Constant) and isinstance(value.value, str) and len(value.value.strip()) >= 4


def _python_contains_sensitive_credential(source: str) -> bool:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if contains_sensitive_credential(node.value):
                return True
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_SENSITIVE_NAME_RE.search(_target_name(target)) for target in targets):
                if _literal_secret(node.value):
                    return True
        elif isinstance(node, ast.keyword) and node.arg and _SENSITIVE_NAME_RE.search(node.arg):
            if _literal_secret(node.value):
                return True
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if _SENSITIVE_NAME_RE.search(key.value) and _literal_secret(value):
                        return True
    return False


def _sense_base(root: Path) -> Path:
    base = root.resolve() / "sense"
    if not _is_within(base.resolve(strict=False), root.resolve()):
        raise ValueError("全局感知目录越出项目根目录")
    _reject_link_components(root, base)
    return base


def _module_dir(root: Path, name: Any) -> tuple[str, Path, Path]:
    module_name = _validate_name(name)
    base = _sense_base(root)
    module = base / module_name
    if not _is_within(module.resolve(strict=False), base.resolve(strict=False)):
        raise ValueError("感知模块路径越出 sense")
    _reject_link_components(root, module)
    return module_name, base, module


def _run_validate(root: Path, name: Any) -> dict[str, Any]:
    module_name, _, module = _module_dir(root, name)
    errors: list[str] = []
    spec = None
    if _is_link(module):
        errors.append("模块目录不允许是符号链接或目录联接")
    elif not module.is_dir():
        errors.append("模块目录不存在")
    else:
        try:
            spec = read_manifest(module, kind_hint="sense", scope="global")
        except ModuleSpecError as exc:
            errors.append(str(exc))
        if spec:
            try:
                compile(spec.update_script.read_text("utf-8-sig"), spec.update_script.name, "exec")
            except (OSError, UnicodeError, SyntaxError) as exc:
                errors.append(f"update_script Python 代码无效：{exc}")
    panel_enabled = False
    panel_path = module / "module" / "panel.json"
    if panel_path.exists() or _is_link(panel_path):
        panel, panel_error = load_module_panel(module, "sense")
        if panel is None:
            errors.append(f"组件面板无效：{panel_error or 'panel.json 无法解析'}")
        else:
            panel_enabled = True
    return {
        "ok": not errors,
        "action": "validate",
        "name": module_name,
        "valid": not errors,
        "errors": errors,
        "health": spec.health if spec else "异常",
        "recent_update": spec.recent_update or "" if spec else "",
        "data_md": spec.input_file.name if spec and spec.input_file else "",
        "panel_enabled": panel_enabled,
    }


def _run_list(root: Path) -> dict[str, Any]:
    base = _sense_base(root)
    if not base.is_dir():
        return {"ok": True, "action": "list", "modules": []}
    modules: list[dict[str, Any]] = []
    for path in sorted(base.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
        if path.name.startswith(".") or path.name == "__pycache__" or not path.is_dir() or _is_link(path):
            continue
        try:
            result = _run_validate(root, path.name)
        except (ValueError, OSError) as exc:
            result = {
                "name": path.name,
                "valid": False,
                "errors": [str(exc)],
                "health": "异常",
                "recent_update": "",
                "data_md": "",
            }
        item = {
            "name": result["name"],
            "health": result["health"],
            "recent_update": result["recent_update"],
            "data_md": result["data_md"],
            "panel_enabled": bool(result.get("panel_enabled")),
            "valid": result["valid"],
            "errors": result["errors"],
        }
        modules.append(item)
    return {"ok": True, "action": "list", "modules": modules}


def _write_text(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content.rstrip())
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _copy_panel_template(target: Path, module_name: str) -> None:
    source = _BUNDLED_SENSE_TEMPLATE / "module"
    if not source.is_dir() or _is_link(source):
        raise RuntimeError(f"根目录感知组件模板不可用：{source}")
    target.mkdir()
    for filename in _PANEL_FILES:
        source_file = source / filename
        if not source_file.is_file() or _is_link(source_file):
            raise RuntimeError(f"根目录感知组件模板文件不可用：{source_file}")
        content = source_file.read_text("utf-8")
        if filename == "panel.json":
            panel = json.loads(content)
            if not isinstance(panel, dict):
                raise RuntimeError("根目录感知组件 panel.json 顶层必须是对象")
            panel["title"] = f"{module_name} · 用户配置"
            content = json.dumps(panel, ensure_ascii=False, indent=2)
        _write_text(target / filename, content)


def _run_create(
    root: Path,
    name: Any,
    explain: Any,
    sense_content: Any,
    data_update: Any,
) -> dict[str, Any]:
    module_name, base, module = _module_dir(root, name)
    explain_text = _required_text(explain, "explain", _MAX_EXPLAIN_CHARS)
    sense_body = _required_text(sense_content, "sense_content", _MAX_MARKDOWN_CHARS)
    if data_update is not None and not isinstance(data_update, str):
        raise ValueError("data_update 必须是字符串")
    update_source = (data_update or "").strip() or _bundled_template("data_update.py")
    if len(update_source) > _MAX_CODE_CHARS:
        raise ValueError(f"data_update 超过最大长度 {_MAX_CODE_CHARS}")
    try:
        tree = ast.parse(update_source, filename="data_update.py", mode="exec")
        compile(tree, "data_update.py", "exec")
    except SyntaxError as exc:
        raise ValueError(f"data_update Python 代码无效：{exc}") from exc
    if _python_contains_sensitive_credential(update_source):
        raise ValueError("data_update 包含疑似硬编码敏感凭据，请改用环境变量读取")

    base.mkdir(parents=True, exist_ok=True)
    _reject_link_components(root, base)
    if module.exists() or _is_link(module):
        raise FileExistsError(f"感知模块已存在：{module_name}")
    manifest = {
        "kind": "sense", "name": module_name, "explain": explain_text,
        "input_file": "sense.md", "input_open": True, "control_open": False,
        "recent_update": datetime.now(_BEIJING).strftime(_TIME_FORMAT),
        "health": "正常", "update_script": "data_update.py",
    }
    temporary = base / f".{module_name}.{uuid.uuid4().hex}.tmp"
    published = False
    try:
        temporary.mkdir()
        write_manifest(temporary / "module.yaml", manifest)
        _write_text(temporary / "sense.md", sense_body)
        _write_text(temporary / "data_update.py", update_source)
        _copy_panel_template(temporary / "module", module_name)
        if module.exists() or _is_link(module):
            raise FileExistsError(f"感知模块已存在：{module_name}")
        os.rename(temporary, module)
        published = True
        validation = _run_validate(root, module_name)
        if not validation["valid"]:
            raise ValueError("创建后的感知模块未通过运行时校验：" + "; ".join(validation["errors"]))
    except Exception:
        if published and module.is_dir() and not _is_link(module):
            shutil.rmtree(module, ignore_errors=True)
        raise
    finally:
        if temporary.is_dir() and not _is_link(temporary):
            shutil.rmtree(temporary, ignore_errors=True)
    return {
        "ok": True,
        "action": "create",
        "name": module_name,
        "explain": explain_text,
        "path": module.relative_to(root.resolve()).as_posix(),
        "files": list(_CREATE_FILES),
        "valid": True,
        "next_steps": [
            "按实际复杂度在模块目录内自由实现；data_update.py 可直接采集，也可作为内部工程适配入口",
            "运行清单声明的更新入口初始化 sense.md 数据",
            "按真实采集参数调整 module/panel.json；保存后无需重启即可由 Web 热加载",
        ],
    }


def run(
    action: str,
    name: str = "",
    explain: str = "",
    sense_content: str = "",
    data_update: str = "",
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    if action not in _ACTIONS:
        raise ValueError(f"未知 sense_creater action：{action}，可选: list / create / validate")
    if not isinstance(context, dict) or not context.get("root"):
        raise ValueError("工具上下文缺少 root")
    root = Path(str(context["root"])).resolve()
    if action == "list":
        return _run_list(root)
    if action == "validate":
        return _run_validate(root, name)
    return _run_create(root, name, explain, sense_content, data_update)


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    if isinstance(error, PermissionError):
        code, category, repair = "permission_denied", "permission_denied", "use_allowed_scope"
    elif isinstance(error, FileExistsError):
        code, category, repair = "module_exists", "conflict", "choose_new_name"
    elif isinstance(error, FileNotFoundError):
        code, category, repair = "not_found", "not_found", "check_name"
    elif isinstance(error, (ValueError, OSError)):
        code, category, repair = "invalid_arguments", "validation_error", "correct_arguments"
    else:
        code, category, repair = "sense_error", "tool_error", "inspect_module_state"
    return {
        "ok": False,
        "operation": operation,
        "error": {"code": code, "category": category, "message": str(error), "repair_action": repair},
    }


def _new_call(operation: str, action: str, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    try:
        result = run(action, context=context, **kwargs)
    except (PermissionError, FileExistsError, FileNotFoundError, ValueError, OSError) as error:
        return _new_failure(operation, error)
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    return value


def sense_list(*, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("sense_list", "list", context)


def sense_create(
    name: str,
    explain: str,
    sense_content: str,
    *,
    context: dict[str, Any],
    data_update: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "sense_create", "create", context,
        name=name, explain=explain, sense_content=sense_content,
        data_update=data_update,
    )


def sense_validate(name: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("sense_validate", "validate", context, name=name)
