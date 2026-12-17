"""Web API 请求体模型。

这些模型集中描述 HTTP 边界，不依赖具体路由注册位置。旧入口
``web.app`` 继续导入并暴露它们，以保持现有导入兼容性。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, StrictStr, model_validator

from run.conversation import GuidanceMode


class PackageReferenceIntent(BaseModel):
    model_config = {"extra": "forbid"}
    binding_id: str = Field(min_length=1, max_length=128, pattern="^[A-Za-z0-9_-]+$")
    expected_binding_revision: int = Field(strict=True, ge=1)
    client_reference_id: str = Field(min_length=1, max_length=128, pattern="^[A-Za-z0-9_-]+$")


class ChatBody(BaseModel):
    user: str
    source: str = Field(default="web", pattern="^(web|app)$")
    session_id: str
    prompt: str = ""
    content: list[dict[str, Any]] = Field(default_factory=list)
    uploaded_files: list[str] = Field(default_factory=list, max_length=20)
    upload_checksums: dict[str, str] = Field(default_factory=dict, max_length=20)
    run_id: str = ""
    plan_id: str = ""
    client_id: str = ""
    capability_references: list[PackageReferenceIntent] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def require_input(self) -> "ChatBody":
        if self.capability_references and (self.source != "web" or self.plan_id):
            raise ValueError("结构化能力包引用仅支持网页普通对话")
        if (
            not self.prompt.strip()
            and not self.content
            and not self.uploaded_files
            and not self.plan_id.strip()
        ):
            raise ValueError("prompt、content、uploaded_files 和 plan_id 不能同时为空")
        return self


class LoginBody(BaseModel):
    username: str
    password: str


class TokenLoginBody(BaseModel):
    token: str


class GuidanceBody(BaseModel):
    user: str
    source: str = Field(default="web", pattern="^(web|app)$")
    session_id: str = Field(min_length=1, max_length=128)
    guidance_id: str = Field(default="", max_length=160)
    guidance: str = Field(default="", max_length=1_000_000)
    mode: GuidanceMode = "interrupt"
    uploaded_files: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def require_input(self) -> "GuidanceBody":
        if not self.guidance.strip() and not self.uploaded_files:
            raise ValueError("guidance 和 uploaded_files 不能同时为空")
        return self


class GuidanceHandoffBody(BaseModel):
    user: str
    source: Literal["web", "app"] = "web"
    session_id: str = Field(min_length=1, max_length=128)
    guidance_id: str = Field(min_length=1, max_length=160)
    execution_id: str = Field(min_length=1, max_length=160)
    action: Literal["background", "stop", "wait"]


class RunCancelBody(BaseModel):
    user: str
    source: str = Field(default="web", pattern="^(web|app)$")
    session_id: str = Field(min_length=1, max_length=128)
    # Accepted from older clients; stopping always cascades to owned work.
    cancel_subagents: StrictBool = True


class WorkspaceAgentGuideBody(BaseModel):
    model_config = {"extra": "forbid"}
    guidance: StrictStr = Field(min_length=1, max_length=8000)


class SessionRenameBody(BaseModel):
    title: str


class SessionMarksBody(BaseModel):
    model_config = {"extra": "forbid"}
    pinned: StrictBool | None = None
    favorite: StrictBool | None = None

    @model_validator(mode="after")
    def require_marks(self) -> "SessionMarksBody":
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("请提供 pinned 或 favorite 布尔值，不允许 null")
        return self


class HistoryTagNameBody(BaseModel):
    model_config = {"extra": "forbid"}
    name: StrictStr = Field(max_length=400)


class HistoryTagAssignmentBody(BaseModel):
    model_config = {"extra": "forbid"}
    source: StrictStr = Field(min_length=1, max_length=128)
    session_id: StrictStr = Field(min_length=1, max_length=128)
    generation: StrictStr = Field(min_length=1, max_length=128, pattern=r"^[^\s\x00-\x1f\x7f]+$")
    selected: StrictBool


class SessionClientBody(BaseModel):
    client_id: str = ""
    lease_sequence: int | None = Field(default=None, strict=True, ge=1, le=9_007_199_254_740_991)


class SessionWithdrawIntegrationBody(BaseModel):
    expected_integration_id: StrictStr = Field(min_length=1, max_length=256)
    expected_integration_count: int = Field(strict=True, ge=1)
    prompt: str = Field(max_length=1_000_000)
    uploaded_files: list[str] = Field(default_factory=list, max_length=20)
    upload_checksums: dict[str, str] = Field(default_factory=dict, max_length=20)


class SoulBody(BaseModel):
    content: str


class TextBody(BaseModel):
    content: str


class KnowledgeEntryBody(BaseModel):
    kind: Literal["file", "directory"]


class KnowledgeTransferBody(BaseModel):
    action: Literal["copy", "move"]
    target_scope: Literal["user", "shared", "global"]
    target_path: str
    auto_rename: StrictBool = False


class MemoryWriteBody(BaseModel):
    content: str
    tier: str | None = None


class PreferencesBody(BaseModel):
    theme: str | None = None
    font_size: str | None = None

    @model_validator(mode="before")
    @classmethod
    def language_is_user_config(cls, value: Any) -> Any:
        if isinstance(value, dict) and {"language", "background"}.intersection(value):
            raise ValueError("语言与背景请通过用户配置 web_ui 保存")
        return value


class SkillToggleBody(BaseModel):
    enabled: bool


class ModulePanelValuesBody(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    clear_secrets: list[str] = Field(default_factory=list, max_length=64)


class ModulePanelActionBody(BaseModel):
    command: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)


class DeleteManyBody(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=10_000)


class RestartBody(BaseModel):
    port: int = Field(ge=1, le=65535)
    force: bool = False


class MemoryComparisonBody(BaseModel):
    model_config = {"extra": "forbid"}
    older_ref: StrictStr = Field(min_length=1, max_length=180)
    newer_ref: StrictStr = Field(min_length=1, max_length=180)
    snapshot: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: StrictBool

    @model_validator(mode="after")
    def require_confirmation(self) -> MemoryComparisonBody:
        if not self.confirmed:
            raise ValueError("必须明确确认本次记忆整理")
        return self


class MemoryReplacementBody(MemoryComparisonBody):
    scope: StrictStr = Field(min_length=1, max_length=120)
    older_text: StrictStr = Field(min_length=1, max_length=300)
    newer_text: StrictStr = Field(min_length=1, max_length=300)
    older_card: StrictStr = Field(min_length=1, max_length=128)
    newer_card: StrictStr = Field(min_length=1, max_length=128)
