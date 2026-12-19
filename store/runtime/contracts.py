"""Versioned market wire contracts and bounded package questionnaires."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Literal

from jsonschema import Draft202012Validator, SchemaError
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

Kind = Literal["knowledge", "agent", "tool", "skill", "sense", "expand", "message_route", "super_workflow"]
Scope = Literal["user", "shared", "global"]
SCOPES = {
    "knowledge": ("user", "shared"), "agent": ("user",), "tool": ("shared",),
    "skill": ("user", "shared"), "sense": ("global",), "expand": ("user", "shared"),
    "message_route": ("user",), "super_workflow": ("user", "shared", "global"),
}
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SHA = re.compile(r"[a-f0-9]{64}")
OTHER_TAG = "其他"
METHOD_BYTES = 64 * 1024
_METHOD_SECRET = re.compile(r"^(?:secrets?|credentials?|id_rsa|id_ed25519)(?:[._ -]|$)", re.I)
_PRIVATE_KEY = re.compile(rb"(?m)^-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[ \t\r]*$")


class StoreError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400, *, effects: str = "none"):
        super().__init__(message)
        self.code, self.status, self.effects = code, status, effects


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def object_from(data: bytes, code: str) -> dict:
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate key")
        return result

    def invalid_constant(_value):
        raise ValueError("non-finite number")

    try:
        value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=invalid_constant)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise StoreError(code, "文档必须是有效的 UTF-8 JSON 对象，且不能有重复字段")


class Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Developer(Model):
    name: str = Field(min_length=1, max_length=160)
    avatar_url: str | None = None


def normalize_tags(tags: list[str]) -> list[str]:
    if len(tags) > 20 or any(not 1 <= len(tag) <= 40 or tag != tag.strip() or not tag.isprintable() for tag in tags):
        raise ValueError("标签须为 1～40 个可见字符，最多 20 个")
    return list(dict.fromkeys(tags))


class MethodSpec(Model):
    document: str = Field(min_length=1, max_length=240)
    # Optional publisher declarations, never tool permissions.
    tools: list[Literal["shell", "file", "network"]] = Field(default_factory=list, max_length=3)
    max_tool_calls: int = Field(default=24, ge=1, le=80)
    timeout_seconds: int = Field(default=900, ge=60, le=3600)
    requires_tool_evidence: bool = True

    @field_validator("document")
    @classmethod
    def check_document(cls, value):
        if (PurePosixPath(value).suffix.casefold() not in {".md", ".txt"} or "\\" in value or ":" in value
                or any(not part or part.startswith(".") or not part.isprintable() for part in value.split("/"))):
            raise ValueError("方法正文须指向组件内的 Markdown 或文本文件")
        return value

    @field_validator("tools")
    @classmethod
    def check_tools(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("方法工具声明不能重复")
        return sorted(value)


def method_document(method: MethodSpec, files: dict[str, bytes]) -> str:
    raw = files.get(method.document)
    if raw is None or len(raw) > METHOD_BYTES:
        raise StoreError("manifest_mismatch", "方法正文缺失或超过 64 KiB")
    if any(_METHOD_SECRET.search(part) for part in method.document.split("/")) or _PRIVATE_KEY.search(raw):
        raise StoreError("package_invalid", "方法正文不能来自凭据文件或包含私钥")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise StoreError("package_invalid", "方法正文必须是 UTF-8 文本") from None
    if not text.strip() or any((ord(c) < 32 and c not in "\r\n\t") or 127 <= ord(c) <= 159 for c in text):
        raise StoreError("package_invalid", "方法正文为空或包含非文本内容")
    return text


class SetupSpec(Model):
    kind: Literal["external_deployment"]
    component: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    guide: str = Field(min_length=1, max_length=240)
    guide_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    summary: str = Field(min_length=1, max_length=500)
    external_network: bool
    executes_build: bool
    starts_service: bool
    runtime_data_policy: Literal["preserve"]

    @field_validator("guide")
    @classmethod
    def check_guide(cls, value):
        return MethodSpec.check_document(value)

    def verify(self, files: dict[str, bytes]) -> str:
        if not files.get("scripts/healthcheck.py"):
            raise StoreError("manifest_mismatch", "部署组件必须提供 scripts/healthcheck.py")
        text = method_document(MethodSpec(document=self.guide), files)
        if digest(files[self.guide]) != self.guide_sha256:
            raise StoreError("manifest_mismatch", "部署指南摘要与声明不符")
        return text


class PackageIdentity(Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=160)
    primary_kind: Kind
    kinds: list[Kind] = Field(default_factory=list, max_length=8)
    version: str = Field(max_length=64)
    compatibility: str = Field(max_length=200)
    supported_scopes: list[Scope] = Field(min_length=1, max_length=3)
    permissions: list[str] = Field(default_factory=list, max_length=32)
    risk: Literal["low", "medium", "high"] | None = None
    developer: Developer | None = None
    license: str | None = Field(default=None, max_length=120)
    source_url: str | None = None
    network_domains: list[str] = Field(default_factory=list, max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=20)
    method: MethodSpec | None = None
    setup: SetupSpec | None = None

    @field_validator("tags")
    @classmethod
    def check_tags(cls, values):
        return normalize_tags(values)

    @field_validator("version")
    @classmethod
    def check_version(cls, value):
        try:
            Version(value)
        except InvalidVersion:
            raise ValueError("无效版本号") from None
        return value

    @field_validator("compatibility")
    @classmethod
    def check_compatibility(cls, value):
        try:
            SpecifierSet(value)
        except InvalidSpecifier:
            raise ValueError("无效兼容范围") from None
        return value

    @field_validator("permissions", "network_domains")
    @classmethod
    def check_list(cls, values):
        if any(not v or len(v) > 253 or any(ord(c) < 32 for c in v) for v in values):
            raise ValueError("无效声明")
        return values

    @model_validator(mode="after")
    def check_scopes(self):
        if len(set(self.supported_scopes)) != len(self.supported_scopes) or not set(self.supported_scopes) <= set(SCOPES[self.primary_kind]):
            raise ValueError("能力类型不支持声明的作用域")
        if self.method and (OTHER_TAG not in self.tags or self.primary_kind not in {"knowledge", "skill"}
                            or set(self.kinds) - {self.primary_kind}):
            raise ValueError("方法须使用「其他」标签，且只能声明一种知识库或技能类型")
        return self


class IndexListing(PackageIdentity):
    summary: str = Field(max_length=2000)
    description: str | None = Field(default=None, max_length=12000)
    downloads: int | None = Field(default=None, ge=0, le=2**53 - 1)
    published_at: str | None = Field(default=None, max_length=40)
    images: list[str] = Field(default_factory=list, max_length=8)
    readme_url: str | None = None
    issues_url: str | None = None
    privacy_url: str | None = None

    @field_validator("published_at")
    @classmethod
    def check_date(cls, value):
        if value is None:
            return None
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is not None:
                return date.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
        raise ValueError("发布时间须含时区")


class IndexEntry(IndexListing):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    package_url: str = Field(min_length=1, max_length=2048)


class Component(Model):
    kind: Kind
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    source: str = Field(max_length=240)
    scope: Scope
    target: str = Field(max_length=256)


class AnswerTarget(Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    path: str = Field(max_length=256)
    format: Literal["yaml"] = "yaml"
    key: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")


class SecretTarget(Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    target: str = Field(max_length=256)
    key: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")


class Manifest(PackageIdentity):
    schema_version: Literal[1]
    questions_schema: str | None = None
    secret_questions_schema: str | None = None
    config_targets: list[AnswerTarget] = Field(default_factory=list, max_length=32)
    secrets: list[SecretTarget] = Field(default_factory=list, max_length=32)
    components: list[Component] = Field(min_length=1, max_length=24)
    dependencies: list[str] = Field(default_factory=list, max_length=24)
    install_hooks: list = Field(default_factory=list, max_length=0)
    uninstall_hooks: list = Field(default_factory=list, max_length=0)
    persistent_paths: list[str] = Field(default_factory=list, max_length=24)
    restart_required: bool = False

    @model_validator(mode="after")
    def check_method_component(self):
        if self.setup and (self.method or self.supported_scopes != ["user"]
                           or any(c.scope != "user" for c in self.components)
                           or sum(c.name == self.setup.component for c in self.components) != 1
                           or self.risk != "high" or (self.setup.external_network and not self.network_domains)):
            raise ValueError("外部部署需要高风险用户包、唯一指南组件和明确网络域名，不能与方法混用")
        if self.method and (len(self.components) != 1 or self.components[0].kind != self.primary_kind):
            raise ValueError("方法须声明一个与主类型一致的组件")
        return self

    @field_validator("dependencies")
    @classmethod
    def check_dependencies(cls, values):
        if len(values) != len(set(values)) or any(not ID.fullmatch(value) for value in values):
            raise ValueError("依赖项必须是唯一的同源能力 ID")
        return values


def model(cls, value, code):
    try:
        return cls.model_validate(value)
    except ValidationError:
        raise StoreError(code, "索引或安装包字段未通过合同校验") from None


def match_index(entry: dict, manifest: Manifest) -> None:
    for key in ("id", "version", "name", "primary_kind", "compatibility"):
        if entry[key] != getattr(manifest, key):
            raise StoreError("manifest_mismatch", "索引与包内清单不一致")
    for key in ("kinds", "supported_scopes", "permissions", "risk"):
        if key == "risk":
            matches = entry.get(key) == getattr(manifest, key)
        else:
            matches = set(entry.get(key, [])) == set(getattr(manifest, key))
        if not matches:
            raise StoreError("manifest_mismatch", "索引与包内声明的类型、作用域或权限不一致")
    if (manifest.setup or entry.get("network_domains")) and set(entry.get("network_domains", [])) != set(manifest.network_domains):
        raise StoreError("manifest_mismatch", "索引与包内声明的网络域名不一致")
    if entry.get("setup") != (manifest.setup.model_dump() if manifest.setup else None):
        raise StoreError("manifest_mismatch", "索引与包内的部署声明不一致")
    method = manifest.method.model_dump() if manifest.method else None
    if set(entry.get("tags", [])) != set(manifest.tags) or entry.get("method") != method:
        raise StoreError("manifest_mismatch", "索引与包内声明的标签或方法不一致")


def compatible(entry: dict, version: Version) -> bool:
    return SpecifierSet(entry["compatibility"]).contains(version, prereleases=True)


_UI_TYPES = {"select": "string", "multiselect": "array", "text": "string", "textarea": "string",
             "number": "number", "boolean": "boolean", "secret": "string"}
_COMMON = {"type", "x-ui", "title", "description", "default", "allow_custom"}
_LIMITS = {"string": {"minLength", "maxLength"}, "array": {"items", "minItems", "maxItems", "uniqueItems"},
           "number": {"minimum", "maximum"}, "boolean": set()}
_EMPTY = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def _validation_field(original):
    field = dict(original)
    if field.get("allow_custom"):
        field.pop("enum", None)
        if "items" in field:
            field["items"] = {"type": "string"}
    return field


def _validator(schema):
    return Draft202012Validator({**schema, "properties": {
        name: _validation_field(field) for name, field in schema["properties"].items()
    }})


def questions(value: dict | None, *, secret: bool) -> dict:
    if value is None:
        return _EMPTY
    props = value.get("properties")
    required = value.get("required", [])
    if (not isinstance(props, dict) or len(props) > 32 or not isinstance(required, list)
            or not all(isinstance(v, str) and v in props for v in required)
            or value.get("type") != "object" or value.get("additionalProperties", False) is not False
            or set(value) - set(_EMPTY) or len(set(required)) != len(required)):
        raise StoreError("manifest_mismatch", "问卷必须是受支持的对象 schema")
    for name, field in props.items():
        if not ID.fullmatch(name) or not isinstance(field, dict):
            raise StoreError("manifest_mismatch", "问卷字段名或格式无效")
        ui = field.get("x-ui")
        kind = _UI_TYPES.get(ui) if isinstance(ui, str) else None
        if kind is None or field.get("type") != kind or (ui == "secret") != secret:
            raise StoreError("manifest_mismatch", "问卷字段与显示类型不一致")
        allowed = _COMMON | _LIMITS[kind] | ({"enum"} if ui == "select" else set()) | ({"write_only"} if secret else set())
        if set(field) - allowed or (secret and (field.get("write_only") is not True or "default" in field)):
            raise StoreError("manifest_mismatch", "问卷使用了不支持的字段，或给密钥设置了默认值")
        if any(key in field and (not isinstance(field[key], str) or len(field[key]) > 1000)
               for key in ("title", "description")):
            raise StoreError("manifest_mismatch", "问卷标题或说明无效")
        if "allow_custom" in field and not isinstance(field["allow_custom"], bool):
            raise StoreError("manifest_mismatch", "allow_custom 必须是布尔值")
        if ui == "multiselect":
            child = field.get("items")
            if not isinstance(child, dict) or child.get("type") != "string" or set(child) - {"type", "enum"}:
                raise StoreError("manifest_mismatch", "多选问题只支持字符串选项")
            options = child.get("enum", [])
        else:
            options = field.get("enum", [])
        if not isinstance(options, list) or len(options) > 50 or any(not isinstance(v, str) or not v or len(v) > 256 for v in options):
            raise StoreError("manifest_mismatch", "问卷选项无效")
        if ui in {"select", "multiselect"} and not options and not field.get("allow_custom"):
            raise StoreError("manifest_mismatch", "枚举题没有提供选项")
        if not options and (ui == "multiselect" and "enum" in field["items"] or ui == "select" and "enum" in field):
            raise StoreError("manifest_mismatch", "不要声明空枚举")
    schema = {**_EMPTY, **value}
    try:
        Draft202012Validator.check_schema(schema)
        validator = _validator(schema)
        for child in schema["properties"].values():
            if "default" in child and not validator.evolve(schema=_validation_field(child)).is_valid(child["default"]):
                raise ValueError("invalid default")
    except (SchemaError, ValueError, TypeError, RecursionError):
        raise StoreError("manifest_mismatch", "问卷校验规则无效") from None
    return schema


def validate_answers(schema: dict, values: dict) -> None:
    if not isinstance(values, dict):
        raise StoreError("invalid_answers", "答案必须是对象")
    try:
        dumps(values)
    except (ValueError, TypeError, RecursionError):
        raise StoreError("invalid_answers", "答案包含无效值") from None
    if (any(name not in schema["properties"] for name in values) or not _validator(schema).is_valid(values)
            or any(values.get(name) in ("", []) for name in schema.get("required", [])) or any(
        len(v) > 8192 if isinstance(v, str) else (
            len(v) > 64 or any(len(s) > 8192 for s in v) if isinstance(v, list) else False
        ) for v in values.values()
    )):
        raise StoreError("invalid_answers", "答案未通过问卷校验")


class SourceInput(Model):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = True


class ConfirmInput(Model):
    preview_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)
    answers: dict[str, Any] = Field(default_factory=dict, max_length=32, repr=False)
    secret_answers: dict[str, str] = Field(default_factory=dict, max_length=32, repr=False)
    keep_data: bool = True
    authorize_setup: bool = False
