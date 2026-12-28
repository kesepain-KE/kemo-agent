from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from run.memory import contains_sensitive_credential
from run.config import scan_markdown_structure, validate_user_name
from plugins._creator_security import (
    is_link as _is_link,
    is_within as _is_within,
    reject_link_components,
)


_INVALID_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_SCOPES = frozenset({"agent_create", "user_create", "shared"})
_ACTIONS = frozenset({"list", "get", "validate", "create", "update", "delete"})
_MAX_CONTENT_CHARS = 500_000


def _validate_name(value: Any) -> str:
    name = str(value or "").strip()
    if (
        not name
        or len(name) > 64
        or name in {".", ".."}
        or name.startswith(".")
        or name.endswith((".", " "))
        or _INVALID_NAME_RE.search(name)
    ):
        raise ValueError("技能名称无效")
    return name


def _reject_link_components(root: Path, target: Path) -> None:
    reject_link_components(root, target, label="技能")


def _base_path(root: Path, user: str, scope: str) -> Path:
    if scope == "shared":
        base = root / "skills"
    else:
        base = root / "users" / user / "user_skills" / scope
    resolved = base.resolve(strict=False)
    if not _is_within(resolved, root):
        raise ValueError("技能作用域路径越界")
    _reject_link_components(root, base)
    return base


def _skill_paths(root: Path, user: str, scope: str, name: Any) -> tuple[str, Path, Path, Path]:
    skill_name = _validate_name(name)
    base = _base_path(root, user, scope)
    skill_dir = base / skill_name
    if not _is_within(skill_dir.resolve(strict=False), base.resolve(strict=False)):
        raise ValueError("技能路径越界")
    _reject_link_components(root, skill_dir)
    return skill_name, base, skill_dir, skill_dir / "SKILL.md"


def _atomic_text(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content.rstrip())
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_text(path: Path) -> str:
    try:
        return path.read_text("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise OSError(f"无法读取技能文件：{exc}") from exc


def _validate_content(content: str) -> list[str]:
    errors: list[str] = []
    lines = content.splitlines()
    structure = scan_markdown_structure(content)
    if not any(heading.level == 1 for heading in structure.headings):
        errors.append("SKILL.md 必须包含一级标题（# 技能名）")

    tool_headings = [
        heading.line
        for heading in structure.headings
        if heading.level == 2 and heading.text.casefold() == "tool"
    ]
    if len(tool_headings) > 1:
        errors.append("SKILL.md 只能包含一个 ## Tool")
    elif tool_headings:
        start = tool_headings[0] + 1
        end = min(
            (
                heading.line
                for heading in structure.headings
                if heading.line >= start and heading.level == 2
            ),
            default=len(lines),
        )
        matches = [
            fence
            for fence in structure.fences
            if start <= fence.start_line < end
            and fence.info.casefold().split(maxsplit=1)[:1] == ["json"]
        ]
        if not matches:
            errors.append("## Tool 下缺少 JSON 代码块")
        elif len(matches) > 1:
            errors.append("## Tool 下只能包含一个 JSON 代码块")
        elif not matches[0].closed:
            errors.append("## Tool 下的 JSON 代码块未闭合")
        else:
            try:
                tool_schema = json.loads(matches[0].content)
            except json.JSONDecodeError as exc:
                errors.append(f"Tool JSON 无效：{exc}")
            else:
                if not isinstance(tool_schema, dict):
                    errors.append("Tool JSON 必须是对象")
    return errors


def _run_list(root: Path, user: str, scope: str) -> dict[str, Any]:
    base = _base_path(root, user, scope)
    if not base.is_dir():
        return {"ok": True, "action": "list", "scope": scope, "skills": []}
    skills: list[dict[str, str]] = []
    for path in sorted(base.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
        if path.name.startswith(".") or path.name == "__pycache__" or not path.is_dir() or _is_link(path):
            continue
        skill_file = path / "SKILL.md"
        if _is_link(skill_file) or not skill_file.is_file():
            continue
        title = path.name
        try:
            structure = scan_markdown_structure(_read_text(skill_file))
            heading = next(
                (item for item in structure.headings if item.level == 1),
                None,
            )
            if heading is not None:
                title = heading.text
        except OSError:
            pass
        skills.append({"name": path.name, "title": title})
    return {"ok": True, "action": "list", "scope": scope, "skills": skills}


def _run_get(root: Path, user: str, scope: str, name: Any) -> dict[str, Any]:
    skill_name, _, skill_dir, skill_file = _skill_paths(root, user, scope, name)
    if _is_link(skill_dir) or _is_link(skill_file):
        raise ValueError("拒绝读取符号链接或目录联接技能")
    if not skill_dir.is_dir() or not skill_file.is_file():
        raise FileNotFoundError(f"技能不存在：{scope}/{skill_name}")
    return {
        "ok": True,
        "action": "get",
        "scope": scope,
        "name": skill_name,
        "content": _read_text(skill_file),
    }


def _run_validate(root: Path, user: str, scope: str, name: Any) -> dict[str, Any]:
    skill_name, _, skill_dir, skill_file = _skill_paths(root, user, scope, name)
    errors: list[str] = []
    if _is_link(skill_dir) or _is_link(skill_file):
        errors.append("技能目录和 SKILL.md 不允许是符号链接或目录联接")
    elif not skill_dir.is_dir():
        errors.append("技能目录不存在")
    elif not skill_file.is_file():
        errors.append("SKILL.md 不存在")
    else:
        try:
            content = _read_text(skill_file)
        except OSError as exc:
            errors.append(str(exc))
        else:
            errors.extend(_validate_content(content))
    return {
        "ok": not errors,
        "action": "validate",
        "scope": scope,
        "name": skill_name,
        "valid": not errors,
        "errors": errors,
    }


def _assemble_skill_content(
    title: Any,
    description: Any,
    instruction: Any,
    tool_schema: Any,
) -> str:
    if not isinstance(title, str) or not title.strip():
        raise ValueError("结构化模式需要非空 title")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("结构化模式需要非空 description")
    instruction_value = instruction.strip() if isinstance(instruction, str) and instruction.strip() else None
    tool_provided = tool_schema is not None
    if instruction_value is not None and tool_provided:
        raise ValueError("instruction 与 tool_schema 只能提供一个")
    if instruction is not None and instruction_value is None:
        raise ValueError("instruction 必须是非空字符串")
    if tool_provided and not isinstance(tool_schema, dict):
        raise ValueError("tool_schema 必须是对象")
    if instruction_value is None and not tool_provided:
        raise ValueError("结构化模式需要 instruction 或 tool_schema")

    lines = [f"# {title.strip()}", "", description.strip()]
    if tool_provided:
        lines.extend(("", "## Tool", "", "```json", json.dumps(tool_schema, ensure_ascii=False, indent=2), "```"))
    else:
        lines.extend(("", instruction_value or ""))
    return "\n".join(lines) + "\n"


def _prepare_content(
    action: str,
    content: Any,
    title: Any,
    description: Any,
    instruction: Any,
    tool_schema: Any,
) -> str:
    if content is not None:
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{action} 需要非空 content")
        body = content.strip()
    else:
        body = _assemble_skill_content(title, description, instruction, tool_schema).strip()
    if len(body) > _MAX_CONTENT_CHARS:
        raise ValueError(f"技能内容超过最大长度 {_MAX_CONTENT_CHARS}")
    if contains_sensitive_credential(body):
        raise ValueError("技能内容包含疑似敏感凭据")
    return body


def run(
    action: str,
    scope: str,
    name: str = "",
    content: str | None = None,
    title: str = "",
    description: str = "",
    instruction: str | None = None,
    tool_schema: dict[str, Any] | None = None,
    source_memories: list[str] | None = None,
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    if action not in _ACTIONS:
        raise ValueError(f"未知 skill_creater action：{action}")
    if scope not in _SCOPES:
        raise ValueError(f"未知 skill_creater scope：{scope}")
    if not isinstance(context, dict) or not context.get("root") or not context.get("user"):
        raise ValueError("工具上下文缺少 root 或 user")
    if context.get("agent") == "self_improve":
        raise PermissionError("self_improve 只提取记忆候选，不再生成技能")
    if context.get("agent") == "memory_temporary_important":
        if (context.get("agent_trigger") != "skill_retry" or scope != "agent_create" or action == "delete"):
            raise PermissionError("仅允许受控技能重试写入 agent_create")
        if action in {"create", "update"} and set(source_memories or []) != set(context.get("conversion_sources") or []):
            raise PermissionError("技能必须绑定待办的全部且仅允许的来源")

    root = Path(str(context["root"])).resolve()
    try:
        user = validate_user_name(str(context["user"]))
    except Exception as exc:
        raise ValueError(str(exc)) from exc

    if action == "list":
        return _run_list(root, user, scope)
    if action == "get":
        return _run_get(root, user, scope, name)
    if action == "validate":
        return _run_validate(root, user, scope, name)

    skill_name, base, skill_dir, skill_file = _skill_paths(root, user, scope, name)
    if action == "delete":
        if _is_link(skill_dir):
            raise ValueError("拒绝删除符号链接或目录联接技能目录")
        if not skill_dir.exists():
            return {"ok": True, "action": action, "scope": scope, "name": skill_name, "deleted": False}
        if not skill_dir.is_dir():
            raise ValueError("技能路径不是目录")
        shutil.rmtree(skill_dir)
        if scope == "agent_create":
            from run.memory import remove_skill_record
            remove_skill_record(root, user, skill_name)
        return {"ok": True, "action": action, "scope": scope, "name": skill_name, "deleted": True}

    body = _prepare_content(action, content, title, description, instruction, tool_schema)
    generated = context.get("agent") == "memory_temporary_important" or source_memories is not None
    resolution = None
    provenance = None
    if generated:
        if scope != "agent_create":
            raise ValueError("记忆来源只能绑定 agent_create 技能")
        from run.memory import quality_errors
        errors = quality_errors(body) + _validate_content(body)
        if errors:
            raise ValueError("生成技能质量门禁：" + "; ".join(errors))
        if not source_memories:
            raise ValueError("自动技能需要 source_memories，不能静默丢失溯源")
        if not isinstance(source_memories, list) or len(source_memories) > 20:
            raise ValueError("source_memories 必须是 1–20 个记忆引用组成的数组")
        # Validate references before touching the filesystem, without marking an
        # old skill active until the new content has actually been published.
        from run.memory import MemoryStore
        store = MemoryStore(root, user, {})
        if context.get("agent") == "memory_temporary_important":
            from run.memory import verify_conversion
            if not verify_conversion(store, source_memories):
                raise PermissionError("仅允许处理当前有效的永久记忆转技能待办")
        for ref in source_memories:
            if (not isinstance(ref, str) or contains_sensitive_credential(ref)
                    or store.locate(ref.split(":", 1)[-1]) is None):
                raise ValueError("来源记忆不存在")
        if action == "create":
            from plugins.skill_creater.generated import resolve_generated_name
            resolved, reuse, resolution = resolve_generated_name(base, skill_name, body)
            if resolution["resolution"] == "needs_similarity_review":
                return {"ok": False, "action": action, "scope": scope, "name": skill_name,
                        "valid": False, "deferred": True, "deduplication": resolution}
            skill_name, base, skill_dir, skill_file = _skill_paths(root, user, scope, resolved)
            if reuse:
                action = "update"
    if action == "create":
        if skill_dir.exists() or _is_link(skill_dir):
            raise FileExistsError(f"技能已存在：{skill_name}")
        base.mkdir(parents=True, exist_ok=True)
        _reject_link_components(root, base)
        skill_dir.mkdir()
        try:
            _atomic_text(skill_file, body)
            validation = _run_validate(root, user, scope, skill_name)
            if not validation["valid"]:
                raise ValueError("创建后的技能未通过校验：" + "; ".join(validation["errors"]))
        except Exception:
            if skill_dir.is_dir() and not _is_link(skill_dir):
                shutil.rmtree(skill_dir, ignore_errors=True)
            raise
    else:
        if _is_link(skill_dir) or _is_link(skill_file):
            raise ValueError("拒绝更新符号链接或目录联接技能")
        if not skill_dir.is_dir() or not skill_file.is_file():
            raise FileNotFoundError(f"技能不存在：{skill_name}")
        previous = _read_text(skill_file)
        try:
            _atomic_text(skill_file, body)
            validation = _run_validate(root, user, scope, skill_name)
            if not validation["valid"]:
                raise ValueError("更新后的技能未通过校验：" + "; ".join(validation["errors"]))
        except Exception:
            _atomic_text(skill_file, previous)
            raise

    if generated:
        from run.memory import record_sources
        provenance = record_sources(root, user, skill_name, source_memories,
                                    merge=bool(resolution and resolution["resolution"] == "reuse_identical"))
        _atomic_text(skill_dir / "memory-provenance.json",
                     json.dumps(provenance, ensure_ascii=False, indent=2))
    return {
        "ok": True,
        "action": action,
        "scope": scope,
        "name": skill_name,
        "path": str(skill_dir),
        "valid": True,
        **({"provenance": provenance, "deduplication": resolution} if generated else {}),
    }


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    if isinstance(error, PermissionError):
        code, category, repair = "permission_denied", "permission_denied", "use_allowed_scope_or_context"
    elif isinstance(error, FileExistsError):
        code, category, repair = "skill_exists", "conflict", "use_skill_update_or_new_name"
    elif isinstance(error, FileNotFoundError):
        code, category, repair = "not_found", "not_found", "check_scope_and_name"
    elif isinstance(error, (ValueError, OSError)):
        code, category, repair = "invalid_arguments", "validation_error", "correct_arguments"
    else:
        code, category, repair = "skill_error", "tool_error", "inspect_skill_state"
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


def skill_list(scope: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("skill_list", "list", context, scope=scope)


def skill_get(scope: str, name: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("skill_get", "get", context, scope=scope, name=name)


def skill_validate(scope: str, name: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("skill_validate", "validate", context, scope=scope, name=name)


def _write_kwargs(
    content: str | None,
    title: str,
    description: str,
    instruction: str | None,
    tool_schema: dict[str, Any] | None,
    source_memories: list[str] | None,
) -> dict[str, Any]:
    return {
        "content": content, "title": title, "description": description,
        "instruction": instruction, "tool_schema": tool_schema,
        "source_memories": source_memories,
    }


def skill_create(
    scope: str,
    name: str,
    *,
    context: dict[str, Any],
    content: str | None = None,
    title: str = "",
    description: str = "",
    instruction: str | None = None,
    tool_schema: dict[str, Any] | None = None,
    source_memories: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "skill_create", "create", context, scope=scope, name=name,
        **_write_kwargs(content, title, description, instruction, tool_schema, source_memories),
    )


def skill_update(
    scope: str,
    name: str,
    *,
    context: dict[str, Any],
    content: str | None = None,
    title: str = "",
    description: str = "",
    instruction: str | None = None,
    tool_schema: dict[str, Any] | None = None,
    source_memories: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "skill_update", "update", context, scope=scope, name=name,
        **_write_kwargs(content, title, description, instruction, tool_schema, source_memories),
    )


def skill_delete(scope: str, name: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("skill_delete", "delete", context, scope=scope, name=name)
