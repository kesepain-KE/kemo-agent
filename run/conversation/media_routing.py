"""Media and provider request preparation for conversation runs."""

from __future__ import annotations

from provider.protocol.models import AudioContent as _AnnotationAudioContent
from provider.protocol.models import FileContent as _AnnotationFileContent
from provider.protocol.models import ImageContent as _AnnotationImageContent
from provider.protocol.models import VideoContent as _AnnotationVideoContent

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from provider.factory import provider_request_slot
from provider.protocol.models import AudioContent, FileContent, ImageContent, TextContent, VideoContent
from provider.schema import ProviderError
from run.agents import AgentRunner
from run.config import MainAgentSourcePolicy, load_config, media_asset_ttl_seconds, provider_runtime_config
from run.infra import EngineError
from run.extensions import (
    AttachmentError, RunAssetResolver, history_attachment_descriptors,
    main_model_supports_input, select_vision_route, retain_media_descriptors, retain_media_aliases,
)
from run.conversation.request_input import uploaded_file_context as _uploaded_file_context


@dataclass(slots=True)
class PreparedProviderRequest:
    config: dict[str, Any]
    source_policy: Any
    runtime_provider: dict[str, Any]
    provider: Any
    uploaded_descriptors: list[dict[str, Any]]
    history_attachments: list[dict[str, Any]]
    provider_media: list[Any]
    direct_asset_ids: set[str]
    vision_route: str | None
    uploaded_file_context: str
    durable_user_content_blocks: list[Any]
    agent_runner: Any

def prepare_provider_request(
    request: dict[str, Any],
    *,
    base: Path,
    user: str,
    source: str,
    session_id: str,
    content_blocks: list[Any],
    dependencies: Any,
    cancel_event: Any,
) -> PreparedProviderRequest:
    config = load_config(user, base)
    source_policy = MainAgentSourcePolicy.from_config(config)
    runtime_provider = provider_runtime_config(config)
    provider = dependencies.provider_factory(runtime_provider)
    uploaded_descriptors = [
        dict(item)
        for item in (request.get("uploaded_files") or [])
        if isinstance(item, dict)
    ]
    # Only verified assets carry an ID worth retaining. The engine boundary also
    # accepts plain path descriptors, which keep their previous behaviour.
    retainable = [
        item for item in uploaded_descriptors if str(item.get("asset_id") or "").strip()
    ]
    if retainable:
        retained = retain_media_descriptors(
            base, user, retainable, source=source, session_id=session_id,
            ttl_seconds=media_asset_ttl_seconds(config),
        )
        refreshed = {str(item["asset_id"]): item for item in retained}
        uploaded_descriptors = [
            refreshed.get(str(item.get("asset_id") or ""), item)
            for item in uploaded_descriptors
        ]
    request = {**request, "uploaded_files": uploaded_descriptors}
    history_attachments = history_attachment_descriptors(uploaded_descriptors)
    image_descriptors = [
        item
        for item in uploaded_descriptors
        if str(item.get("media_kind") or "") == "image"
        or bool(item.get("is_image"))
    ]
    inline_images = [
        item for item in content_blocks if isinstance(item, ImageContent)
    ]
    vision_route: str | None = None
    provider_media: list[_AnnotationImageContent | _AnnotationAudioContent | _AnnotationVideoContent | _AnnotationFileContent] = []
    direct_asset_ids: set[str] = set()
    resolver = RunAssetResolver(base, user, uploaded_descriptors)
    if image_descriptors or inline_images:
        vision_route = select_vision_route(
            config,
            runtime_provider,
            provider,
            cancel_event=cancel_event,
        )
        if vision_route == "dedicated" and inline_images:
            raise EngineError(
                "主模型未声明图片输入能力，inline content 图片不能直接发送；"
                "请将图片登记为运行资产，或把本地路径交给 multimodal 专用工具（analyze_image 等）"
            )
        if vision_route == "main":
            try:
                if str(runtime_provider.get("type") or "") == "chat":
                    provider_media.extend(
                        resolver.image_content(
                            str(item["asset_id"]),
                            provider="chat",
                        )
                        for item in image_descriptors
                    )
                    direct_asset_ids.update(
                        str(item["asset_id"]) for item in image_descriptors
                    )
            except AttachmentError as exc:
                raise EngineError(str(exc)) from None
    inline_media_kinds = {
        "audio"
        if isinstance(item, AudioContent)
        else "video"
        if isinstance(item, VideoContent)
        else "file"
        for item in content_blocks
        if isinstance(item, (AudioContent, VideoContent, FileContent))
    }
    for media_kind in sorted(inline_media_kinds):
        if not main_model_supports_input(
            config,
            runtime_provider,
            provider,
            media_kind,
            cancel_event=cancel_event,
        ):
            raise EngineError(
                f"主模型未声明 {media_kind} 输入能力，不能直接接收 inline content；"
                "请将媒体登记为运行资产后调用 multimodal 专用工具（analyze_image/analyze_video/analyze_file 等）"
            )
    if uploaded_descriptors and str(runtime_provider.get("type") or "") == "kemo":
        upload_asset = getattr(provider, "upload_asset", None)
        wait_asset_ready = getattr(provider, "wait_asset_ready", None)
        for item in uploaded_descriptors:
            asset_id = str(item.get("asset_id") or "")
            media_kind = str(item.get("media_kind") or "file")
            should_direct = (
                vision_route == "main"
                if media_kind == "image"
                else main_model_supports_input(
                    config,
                    runtime_provider,
                    provider,
                    media_kind,
                    cancel_event=cancel_event,
                )
            )
            if not asset_id or not should_direct:
                continue
            if not callable(upload_asset) or not callable(wait_asset_ready):
                raise EngineError("Kemo Provider 未实现完整多模态 Asset 客户端")
            try:
                path, verified = resolver.local_asset(
                    asset_id, expected_kind=media_kind
                )
                with provider_request_slot(config, cancel_event=cancel_event):
                    remote = upload_asset(
                        path,
                        metadata={
                            "user": user,
                            "session_id": session_id,
                            "purpose": "input",
                            "capability": "conversation",
                        },
                        idempotency_key=f"{uuid4().hex}:{asset_id}",
                        checksum_sha256=str(verified["checksum_sha256"]),
                        mime_type=str(verified["mime_type"]),
                        cancel_event=cancel_event,
                    )
                    remote = wait_asset_ready(
                        remote,
                        cancel_event=cancel_event,
                    )
                retain_media_aliases(
                    base, user, {str(getattr(remote, "id")): asset_id}, source=source, session_id=session_id,
                )
                provider_media.append(
                    resolver.remote_content(
                        asset_id,
                        remote_asset_id=str(getattr(remote, "id")),
                    )
                )
                direct_asset_ids.add(asset_id)
            except (AttachmentError, ProviderError) as exc:
                raise EngineError(str(exc)) from None
    uploaded_file_context = _uploaded_file_context(
        request,
        vision_route=vision_route,
        direct_asset_ids=direct_asset_ids,
        file_understanding=(
            runtime_provider.get("type") == "kemo"
            and bool(str((config.get("multimodal_models") or {}).get("file_understanding") or "").strip())
        ),
    )
    durable_user_content_blocks = []
    for block in content_blocks:
        if isinstance(block, (ImageContent, AudioContent, VideoContent, FileContent)):
            provider_media.append(block)
            durable_user_content_blocks.append(TextContent(
                text=f"[{block.type} 输入资产：{block.asset_id or 'inline'}；"
                "原生内容仅随首次成功请求提供]"
            ))
        else:
            durable_user_content_blocks.append(block)
    if uploaded_file_context:
        # Keep a stable attachment reference in history, but never persist
        # transient inline Base64 or remote Provider Asset blocks generated
        # for this request. This also guarantees that attachment-only rounds
        # remain valid MessageItems when the next round rebuilds context.
        durable_user_content_blocks.append(
            TextContent(text=uploaded_file_context)
        )
    agent_runner = AgentRunner(
        base,
        user,
        config=config,
        provider_factory=dependencies.provider_factory,
    )
    return PreparedProviderRequest(
        config=config,
        source_policy=source_policy,
        runtime_provider=runtime_provider,
        provider=provider,
        uploaded_descriptors=uploaded_descriptors,
        history_attachments=history_attachments,
        provider_media=provider_media,
        direct_asset_ids=direct_asset_ids,
        vision_route=vision_route,
        uploaded_file_context=uploaded_file_context,
        durable_user_content_blocks=durable_user_content_blocks,
        agent_runner=agent_runner,
    )
