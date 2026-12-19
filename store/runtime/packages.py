"""Untrusted package bytes become a reviewed, declarative install plan."""

from __future__ import annotations

import ast
import io
import re
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import yaml

from agents._runtime.schema import AgentError, _load_manifest
from message.plugin_contracts import MessagePluginConfig, MessagePluginError
from plugins.manifest import PluginManifestError, parse_plugin_manifest
from run.config import PromptRegistrationError, parse_skill_descriptor
from run.modules import ModuleKind, read_manifest
from typing import cast
from web.errors import InvalidRequestError
from web.services._io import atomic_write
from web.services._paths import _validated_skill_archive_path, _zip_member_kind
from web.services.message_workspace import MessageWorkspaceSpec
from web.services.module_panels import load_module_panel
from web.services.module_workspace_schema import workspace_declaration

from . import network
from .contracts import SCOPES, SHA, Component, Manifest, StoreError, compatible, digest, dumps, match_index, method_document, model, object_from, questions
from .state import State, guarded

ZIP_MAX = 16 * 1024 * 1024
EXPANDED_MAX = 64 * 1024 * 1024
CACHE_MAX = 2048 * 1024 * 1024
ZIP_FILES = 4096
_METADATA = 128 * 1024
_SECRET_FILE = re.compile(r"^(?:secrets?|credentials?|id_rsa|id_ed25519)(?:[._ -]|$)", re.I)
_MANIFEST = "kemo-package.json"


def archive_path(value: str) -> PurePosixPath:
    if (not value or len(value) > 240 or "\\" in value
            or any(not part or part.startswith(".") or part.casefold() in {"__pycache__", "node_modules"}
                   or len(part) > 96 or any(ord(char) < 32 for char in part) for part in value.split("/"))):
        raise StoreError("package_invalid", "包路径无效或包含隐藏文件")
    try:
        return _validated_skill_archive_path(value)
    except InvalidRequestError:
        raise StoreError("package_invalid", "包路径不兼容或越出允许范围") from None


def zip_files(data: bytes) -> dict[str, bytes]:
    if len(data) > ZIP_MAX:
        raise StoreError("package_too_large", "ZIP 超过 16 MiB", 413)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > ZIP_FILES or sum(e.file_size for e in entries) > EXPANDED_MAX:
                raise StoreError("package_too_large", "ZIP 展开内容超过 64 MiB 或 4096 项", 413)
            files, visited, paths = {}, set(), {}
            for info in entries:
                name = info.orig_filename.removesuffix("/")
                path = archive_path(name)
                if (info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or info.file_size > max(1, info.compress_size) * 250):
                    raise StoreError("package_invalid", "ZIP 包含加密文件、不支持的压缩方式或异常压缩比")
                kind = _zip_member_kind(info)
                for i in range(len(path.parts)):
                    key = "/".join(path.parts[:i + 1])
                    normalized = key.casefold()
                    node = key, kind if i == len(path.parts) - 1 else "directory"
                    if paths.setdefault(normalized, node) != node:
                        raise StoreError("package_invalid", "ZIP 路径含大小写冲突或文件目录冲突")
                if name.casefold() in visited:
                    raise StoreError("package_invalid", "ZIP 包含重复路径")
                visited.add(name.casefold())
                if kind == "file":
                    files[name] = archive.read(info)
            return files
    except (zipfile.BadZipFile, InvalidRequestError, ValueError, OSError, NotImplementedError, RuntimeError) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError("package_invalid", "ZIP 损坏、压缩方式不支持或包含特殊文件") from None


def unwrap(files: dict[str, bytes], filename: str) -> dict[str, bytes]:
    if filename in files:
        return files
    roots = {name.split("/", 1)[0] for name in files}
    if len(roots) == 1:
        prefix = next(iter(roots)) + "/"
        if prefix + filename in files:
            return {key.removeprefix(prefix): value for key, value in files.items()}
    raise StoreError("manifest_mismatch", f"ZIP 根目录或唯一外层目录须包含 {filename}")


def _json_member(files, name):
    if name not in files or len(files[name]) > _METADATA:
        raise StoreError("manifest_mismatch", "包内清单文件缺失或超过大小限制")
    return object_from(files[name], "manifest_mismatch")


def tree_root(kind, scope, user):
    return {
        ("knowledge", "user"): f"users/{user}/knowledge/store", ("knowledge", "shared"): "knowledge/share/store",
        ("agent", "user"): f"users/{user}/agents", ("tool", "shared"): "plugins",
        ("skill", "user"): f"users/{user}/user_skills/user_create", ("skill", "shared"): "skills",
        ("sense", "global"): "sense", ("expand", "user"): f"users/{user}/expand",
        ("expand", "shared"): "expand/share", ("message_route", "user"): "message/out",
    }[(kind, scope)]


def component_target(component: Component, package, selected_scope):
    scope, kind = component.scope, component.kind
    allowed = kind != "super_workflow" and scope in SCOPES[kind]
    if not allowed or (package.primary_kind != "super_workflow" and scope != selected_scope):
        raise StoreError("unsupported_scope", "组件类型不支持此作用域")
    # User approval of a narrower install cannot authorize wider components.
    if ("user", "shared", "global").index(scope) > ("user", "shared", "global").index(selected_scope):
        raise StoreError("unsupported_scope", "组合包包含超出所选作用域的组件")
    if kind == "knowledge" and component.name != package.id:
        raise StoreError("manifest_mismatch", "知识库组件名称须为包 ID")
    if component.name in {"register", "configuration", "manifest", "init", "main", "plugins", "out", "global", "share"}:
        raise StoreError("target_conflict", "组件使用了运行时保留名称")
    archive_path(component.target)
    target = f"{tree_root(kind, scope, '{user}')}/{component.name}"
    if component.target != target:
        raise StoreError("target_conflict", "组件目标不符合现有领域安装目录")
    return target


def managed_digest(raw, *, module_manifest=False):
    if raw is None:
        return None
    if module_manifest:
        try:
            body = yaml.safe_load(raw)
            if isinstance(body, dict):
                raw = dumps({k: v for k, v in body.items() if k not in {"health", "recent_update"}}).encode()
        except (yaml.YAMLError, ValueError, TypeError, RecursionError):
            raise StoreError("target_conflict", "组件清单不可校验", 409) from None
    return digest(raw)


def _split_component(files, kind, name):
    anchor = {"skill": "SKILL.md", "agent": "agent.json", "tool": "plugin.yaml",
              "sense": "module.yaml", "expand": "module.yaml", "message_route": "message.json"}.get(kind)
    if anchor:
        return unwrap(files, anchor)
    prefix = name + "/"
    return {key.removeprefix(prefix): data for key, data in files.items()} if files and all(
        key.startswith(prefix) for key in files
    ) else files


def _inventory_paths(files, kind):
    if not files:
        raise StoreError("manifest_mismatch", "组件 ZIP 为空")
    for name in files:
        path = PurePosixPath(name)
        if kind == "skill" and path.name.casefold() == "skill.md" and name != "SKILL.md":
            raise StoreError("manifest_mismatch", "每个技能组件只能声明一个 SKILL.md")
        if (_SECRET_FILE.search(path.name) or path.name.casefold() in {"_runtime.json", "_last_run.json"}
                or path.suffix.casefold() in {".db", ".sqlite", ".sqlite3", ".key", ".pem", ".pfx", ".p12"}
                or kind != "knowledge" and path.parts[0].casefold() in {"artifacts", "data", "logs", "runtime"}):
            raise StoreError("package_invalid", "组件不能携带密钥、数据库或本机运行数据")


def component_static(root, directory, component, user):
    """Use each existing loader without running package code. Return seed paths and enabled state."""
    kind, scope = component["kind"], component["scope"]
    seeds = set()
    enabled = None
    try:
        if kind == "skill":
            parse_skill_descriptor(directory / "SKILL.md", scope=scope, root=root)
        elif kind == "agent":
            enabled = _load_manifest(directory / "agent.json", source="user", root=root).enabled
        elif kind == "tool":
            tool = parse_plugin_manifest(directory / "SKILL.md", root=root).tool
            entry = archive_path(tool["entrypoint"].split(":", 1)[0])
            if tool.get("origin") != "user" or not directory.joinpath(*entry.parts).is_file():
                raise StoreError("manifest_mismatch", "市场工具须声明 origin: user 且入口文件必须存在")
            enabled = tool["enabled"]
        elif kind in {"sense", "expand"}:
            spec = read_manifest(directory, kind_hint=cast(ModuleKind, kind), scope=scope)
            workspace_declaration(spec)
            panel, warnings = load_module_panel(directory, kind)
            if warnings:
                raise StoreError("manifest_mismatch", "模块面板未通过运行时校验")
            if spec.input_file:
                seeds.add(spec.input_file.relative_to(directory).as_posix())
            if panel:
                seeds.update(row["values" if row["kind"] == "config" else "source"] for row in panel["containers"]
                             if row["kind"] in {"config", "status"})
            enabled = spec.input_open or spec.control_open
        elif kind == "message_route":
            config = MessagePluginConfig.load(root, directory)
            if config.bound_user != user or config.platform != component["name"]:
                raise StoreError("unsupported_scope", "消息路由须绑定当前用户，且目录名与平台一致")
            workspace_declaration(MessageWorkspaceSpec.load(root, directory))
            # Inspect the existing three entry contracts without importing package code.
            signatures = {"input": ("start", "stop"), "output": ("send",), "detect": ("check",)}
            for role, required in signatures.items():
                tree = ast.parse(config.module_path(role).read_text("utf-8-sig"))
                functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
                if not set(required) <= functions:
                    raise StoreError("manifest_mismatch", "消息路由没有声明运行时要求的入口函数")
            seeds.add(config.message_buffer)
            for name in component.get("files", {}):
                if name == config.files_dir or name.startswith(config.files_dir + "/"):
                    raise StoreError("package_invalid", "消息路由不能携带附件运行数据")
        elif not any(path.suffix.casefold() in {".md", ".txt"} for path in directory.rglob("*") if path.is_file()):
            raise StoreError("manifest_mismatch", "知识库组件必须包含 Markdown 或文本内容")
    except (AgentError, PromptRegistrationError, PluginManifestError, MessagePluginError,
            InvalidRequestError, OSError, ValueError, SyntaxError, RecursionError):
        raise StoreError("manifest_mismatch", f"{component['name']} 未通过 {kind} 的运行时清单校验") from None
    return seeds, enabled


def _targets(package, normal, secret):
    prefix = f"store/data/users/{{user}}/store_data/{package.id}/"
    result = {}
    files, keys = {}, set()
    for is_secret, fields, targets in ((False, normal, package.config_targets), (True, secret, package.secrets)):
        for target in targets:
            name = target.target if is_secret else target.path
            archive_path(name)
            tail = name.removeprefix(prefix)
            if is_secret:
                if not name.startswith(prefix) or not tail.startswith("private/"):
                    raise StoreError("manifest_mismatch", "密钥目标须在包专属的 private/ 目录")
                tail = tail.removeprefix("private/")
            if not name.startswith(prefix) or "/" in tail or not tail.endswith((".yaml", ".yml")):
                raise StoreError("manifest_mismatch", "问卷必须写入包专属目录中的独立 YAML")
            location = name.casefold()
            key = location, target.key
            if (target.id not in fields["properties"] or target.id in result or key in keys
                    or files.setdefault(location, (name, is_secret)) != (name, is_secret)):
                raise StoreError("manifest_mismatch", "问卷字段与写入目标不匹配或冲突")
            result[target.id] = {"path": name, "key": target.key, "secret": is_secret}
            keys.add(key)
    if set(result) != set(normal["properties"]) | set(secret["properties"]) or set(normal["properties"]) & set(secret["properties"]):
        raise StoreError("manifest_mismatch", "每个问卷字段须声明一个独立写入位置")
    for value in package.persistent_paths:
        archive_path(value.rstrip("/"))
        if value.rstrip("/") != prefix.rstrip("/") and not value.startswith(prefix):
            raise StoreError("target_conflict", "保留路径须在包专属数据目录内")
    return result


def manifest_digest(manifest):
    # Omit only the new absent field: old releases already have immutable digests.
    fields = manifest.model_dump(mode="json")
    if not manifest.setup:
        fields.pop("setup")
    return digest(dumps(fields).encode())


@dataclass(slots=True)
class Payload:
    manifest: Manifest
    normal: dict
    secret: dict
    config: dict
    components: list[dict]
    contents: list[dict[str, bytes]]
    checksum: str

    def metadata(self, user):
        scopes = {item["kind"] for item in self.components}
        return {
            "package_id": self.manifest.id, "name": self.manifest.name, "version": self.manifest.version,
            "manifest_digest": manifest_digest(self.manifest),
            **({"setup": self.manifest.setup.model_dump()} if self.manifest.setup else {}),
            "compatibility": self.manifest.compatibility,
            "primary_kind": self.manifest.primary_kind, "kinds": [self.manifest.primary_kind, *sorted(scopes - {self.manifest.primary_kind})],
            "package_sha256": self.checksum, "permissions": sorted(set(self.manifest.permissions)),
            "network_domains": sorted(set(self.manifest.network_domains)), "dependencies": self.manifest.dependencies,
            "questions_schema": self.normal, "secret_questions_schema": self.secret, "config_targets": self.config,
            "components": self.components,
            "restart_required": self.manifest.restart_required or "message_route" in scopes,
            "targets": [item["target"] for item in self.components] + sorted({
                item["path"].replace("{user}", user) for item in self.config.values()
            }),
        }


def _read_archive(raw, entry):
    checksum = digest(raw)
    if entry and checksum != entry["sha256"]:
        raise StoreError("checksum_mismatch", "下载字节与索引 SHA-256 不一致", 409)
    files = unwrap(zip_files(raw), _MANIFEST)
    doc = _json_member(files, _MANIFEST)
    if type(doc.get("schema_version")) is not int:
        raise StoreError("manifest_mismatch", "包清单必须声明 schema_version=1")
    package = model(Manifest, doc, "manifest_mismatch")
    if entry:
        match_index(entry, package)
    kinds = {component.kind for component in package.components}
    if (package.primary_kind != "super_workflow" and package.primary_kind not in kinds
            or kinds - {package.primary_kind} != set(package.kinds) - {package.primary_kind}
            or package.id in package.dependencies):
        raise StoreError("manifest_mismatch", "组件类型、依赖与包声明不一致")
    return package, files, checksum


def _component_files(files, component):
    source = archive_path(component.source).as_posix()
    if not source.startswith("components/") or source not in files or not source.endswith(".zip"):
        raise StoreError("manifest_mismatch", "组件须指向 components/ 下的 ZIP")
    data = _split_component(zip_files(files[source]), component.kind, component.name)
    _inventory_paths(data, component.kind)
    return data


def read_method(raw, entry):
    package, files, checksum = _read_archive(raw, entry)
    if not package.method:
        raise StoreError("method_not_found", "该版本没有方法文档", 404)
    component = package.components[0]
    for scope in package.supported_scopes:
        component_target(component, package, scope)
    archive_path(package.method.document)
    text = method_document(package.method, _component_files(files, component))
    return {"name": package.name, "version": package.version, "sha256": checksum, "text": text}


def release_manifest(raw):
    manifest, _, _ = _read_archive(raw, None)
    return manifest_digest(manifest), manifest.compatibility


def project_payload(payload, user, users, *, materialize=False):
    if users == [user] and not materialize:
        return payload
    components, contents = [], []
    for item, files in zip(payload.components, payload.contents, strict=True):
        if item["scope"] != "user":
            if not materialize:
                components.append(item)
                contents.append(files)
            continue
        for subject in users:
            target = f"{tree_root(item['kind'], 'user', subject)}/{item['name']}"
            components.append({**item, "target": target, "subject_user": subject})
            contents.append(files)
    return replace(payload, components=components, contents=contents)


def read_payload(state, raw, *, user, version, scope=None, entry=None):
    package, files, checksum = _read_archive(raw, entry)
    if package.method:
        raise StoreError("method_read_only", "方法文档只能在能力市场查看，不会安装或执行", 409)
    if not compatible({"compatibility": package.compatibility}, version):
        raise StoreError("incompatible_version", "安装包不兼容当前 Kemo 版本", 409)
    if scope is None:
        scope = next((chosen for chosen in ("user", "shared", "global") if chosen in package.supported_scopes
                      and all(("user", "shared", "global").index(c.scope) <= ("user", "shared", "global").index(chosen)
                              for c in package.components)), None)
    if scope not in package.supported_scopes:
        raise StoreError("unsupported_scope", "能力包不支持该安装作用域")
    def schema(name, secret):
        return questions(_json_member(files, archive_path(name).as_posix()) if name else None, secret=secret)

    normal = schema(package.questions_schema, False)
    secret = schema(package.secret_questions_schema, True)
    cfg = _targets(package, normal, secret)
    results, contents, seen = [], [], set()
    size, count = 0, 0
    folder = state.directory
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="validate-", dir=folder) as temp:
        for i, component in enumerate(package.components):
            target = component_target(component, package, scope).replace("{user}", user)
            if target.casefold() in seen:
                raise StoreError("manifest_mismatch", "组件安装目标不得重复")
            seen.add(target.casefold())
            data = _component_files(files, component)
            if package.setup and component.name == package.setup.component:
                package.setup.verify(data)
            count += len(data)
            size += sum(map(len, data.values()))
            if size > EXPANDED_MAX or count > ZIP_FILES:
                raise StoreError("package_too_large", "所有组件合计超过 64 MiB 或 4096 文件", 413)
            if component.kind == "message_route":
                config = _json_member(data, "message.json")
                if config.get("bound_user") == "{user}":
                    config["bound_user"] = user
                    data["message.json"] = dumps(config).encode()
            directory = Path(temp) / str(i) / component.name
            for path, content in data.items():
                file = directory / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(content)
            item = {"target": target, "kind": component.kind, "scope": component.scope,
                    "name": component.name, "files": {name: digest(body) for name, body in data.items()}}
            seeds, _enabled = component_static(state.root, directory, item, user)
            item["seeds"] = sorted(seeds & data.keys())
            item["managed_files"] = {
                name: managed_digest(raw, module_manifest=component.kind in {"sense", "expand"} and name == "module.yaml")
                for name, raw in data.items() if name not in seeds
            }
            item["subject_user"] = user if component.scope == "user" else ""
            if component.kind == "message_route":
                item["machine_id"] = MessagePluginConfig.load(state.root, directory).machine_id
            results.append(item)
            contents.append(data)
    return Payload(package, normal, secret, cfg, results, contents, checksum), scope


def cached_package(state: State, checksum: str) -> bytes:
    if not SHA.fullmatch(checksum):
        raise StoreError("checksum_mismatch", "包摘要无效", 409)
    path = guarded(state.directory, f"packages/{checksum}.zip")
    if not path.is_file() or path.stat().st_size > ZIP_MAX:
        raise StoreError("package_unavailable", "暂存包不可用，请重新预览", 409)
    raw = path.read_bytes()
    if digest(raw) != checksum:
        raise StoreError("checksum_mismatch", "暂存包摘要已变化，请重新预览", 409)
    return raw


def remember(state, raw, checksum):
    path = guarded(state.directory, f"packages/{checksum}.zip")
    with state.db(write=True):
        if path.is_file() and path.stat().st_size <= ZIP_MAX and digest(path.read_bytes()) == checksum:
            return
        path.parent.mkdir(exist_ok=True)
        size = sum(file.stat().st_size for file in path.parent.glob("*.zip") if file != path and file.is_file())
        if size + len(raw) > CACHE_MAX:
            raise StoreError("cache_full", "市场包缓存已达 2 GiB，未继续暂存", 409)
        atomic_write(path, raw)


def download(state, entry, *, source_url: str):
    try:
        return cached_package(state, entry["sha256"])
    except StoreError as exc:
        if exc.code not in {"package_unavailable", "checksum_mismatch"}:
            raise
    raw, _ = network.fetch(entry["package_url"], ZIP_MAX, size_code="package_too_large", source_url=source_url)
    if digest(raw) != entry["sha256"]:
        raise StoreError("checksum_mismatch", "下载字节与索引 SHA-256 不一致", 409)
    return raw
