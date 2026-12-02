"""Prepare structured run-time guidance for the provider/tool boundary."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import logging
from pathlib import Path
from uuid import uuid4
from typing import TYPE_CHECKING, Any, Callable, Iterable

from events import RunEvent
from provider.factory import provider_request_slot
from provider.protocol.models import (
    AudioContent,
    FileContent,
    ImageContent,
    TextContent,
    VideoContent,
)
from provider.schema import ProviderError
from run.extensions import (
    AttachmentError,
    RunAssetResolver,
    history_attachment_descriptors,
)
from run.conversation.guidance import GuidanceInput, GuidanceMailbox, HandoffAction, normalize_guidance
from run.extensions import (
    main_model_supports_input, select_vision_route, retain_media_descriptors, retain_media_aliases,
)
from run.config import media_asset_ttl_seconds
from run.conversation.request_input import content_for_message, uploaded_file_context
from run.retry import HOST_CONTROL_EXCEPTIONS

if TYPE_CHECKING:
    from run.cards import IntegrationStore
    from run.tools import ToolRuntime


def guidance_failure_details(values: Iterable[Any], reason: str) -> list[dict[str, Any]]:
    """Describe undelivered inputs without claiming execution or leaking paths."""

    details = []
    for raw in values:
        item = normalize_guidance(raw)
        if item is None:
            continue
        detail = item.history_detail()
        detail["uploaded_files"] = history_attachment_descriptors(item.uploaded_files)
        detail.update(
            ok=False, status="not_applied", reason=reason,
            note="本轮已结束，此引导未进入模型请求，也未自动排入下一轮；请重新发送。",
        )
        details.append(detail)
    return details


@dataclass(slots=True)
class InterruptGuidance:
    """An interrupt and its foreground targets when the mailbox was drained."""

    item: GuidanceInput
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    unconfirmed: set[str] = field(default_factory=set)
    choosing: set[str] = field(default_factory=set)
    waiting: set[str] = field(default_factory=set)
    stopping: set[str] = field(default_factory=set)
    approved: set[str] = field(default_factory=set)

    def _notice(self, target, status, message, **detail) -> RunEvent:
        return RunEvent(
            type="guidance_handoff", content=message, tool_name=target["name"],
            tool_call_id=target["tool_call_id"], metadata={
                "guidance_id": self.item.id, "execution_id": target["id"],
                "status": status, **detail,
            },
        )

    def _confirm(self, target, mailbox: GuidanceMailbox | None, message: str, *, reason: str,
                 transferable: bool = False) -> RunEvent:
        execution_id = target["id"]
        actions: tuple[HandoffAction, ...] = ("background", "stop", "wait") if transferable else ("stop", "wait")
        if mailbox is not None and mailbox.request_handoff_choice(self.item.id, execution_id, actions):
            self.choosing.add(execution_id)
            return self._notice(target, "awaiting_confirmation", message, reason=reason, actions=list(actions))
        self.waiting.add(execution_id)
        return self._notice(target, "failed", message, reason=reason)

    def advance(self, runtime: ToolRuntime, mailbox: GuidanceMailbox | None = None,
                ensure_owner: Callable[[], None] | None = None) -> Iterable[RunEvent]:
        from run.tools import ShellHandoffUncertain

        for execution_id, target in list(self.targets.items()):
            if runtime.cancel_event.is_set():
                return
            if execution_id in self.unconfirmed or execution_id in self.waiting or execution_id in self.stopping:
                continue
            if execution_id in self.choosing:
                assert mailbox is not None
                action = mailbox.take_handoff_choice(self.item.id, execution_id)
                if action is None:
                    continue
                self.choosing.remove(execution_id)
                if action == "wait":
                    self.waiting.add(execution_id)
                    yield self._notice(target, "waiting", "继续等待此调用结束")
                    continue
                if action == "stop":
                    self.stopping.add(execution_id)
                    if runtime.stop_for_guidance(execution_id):
                        yield self._notice(target, "stopping", "正在停止此调用")
                    continue
                self.approved.add(execution_id)
            state = runtime.guidance_handoff_state(execution_id)
            if state == "waiting":
                continue
            if state == "unavailable":
                yield self._confirm(target, mailbox, "此调用不能转后台。", reason="not_transferable")
                continue
            if state == "confirm" and execution_id not in self.approved:
                yield self._confirm(target, mailbox, "转后台后，此调用仍会继续执行，可能产生写入或外部影响。",
                                    reason="side_effects", transferable=True)
                continue
            try:
                if ensure_owner is not None:
                    ensure_owner()
                runtime.handoff_tool(execution_id)
            except HOST_CONTROL_EXCEPTIONS:
                raise
            except ShellHandoffUncertain:
                # Only the original receipt or normal result can resolve this.
                self.unconfirmed.add(execution_id)
                yield self._notice(target, "unconfirmed", "暂时无法核对移交回执；引导已保留，不会重新启动调用。",
                                   reason="receipt_unconfirmed")
            except Exception as error:
                if runtime.cancel_event.is_set() or runtime.guidance_handoff_state(execution_id) == "waiting":
                    continue  # A terminal claim won while the job was being prepared.
                if isinstance(error, ValueError) and str(error) == "后台活动作业数量已达到用户上限":
                    reason, message = "quota_full", "后台作业名额已满"
                else:
                    logging.getLogger(__name__).exception("工具移交登记失败：%s", execution_id)
                    reason, message = "registration_failed", "后台作业登记失败"
                yield self._confirm(target, mailbox, f"{message}，此调用仍在前台运行。", reason=reason)

    def observe(self, result: RunEvent, mailbox: GuidanceMailbox | None = None) -> RunEvent | None:
        execution_id = result.metadata["execution_id"]
        status = result.metadata.get("status")
        if result.metadata.get("execution_live"):
            if execution_id in self.stopping and status in {"cancelling", "stop_exit_unconfirmed"}:
                return self._notice(self.targets[execution_id], "stopping", "已请求停止，尚未确认此调用退出")
            return None
        was_unconfirmed = execution_id in self.unconfirmed
        self.unconfirmed.discard(execution_id)
        target = self.targets.pop(execution_id, None)
        if target is None:
            return None
        if mailbox is not None:
            mailbox.close_handoff_choice(self.item.id, execution_id)
        if status == "handed_off":
            return self._notice(target, "handed_off", "已转后台", job_id=result.result["job_id"])
        if execution_id in self.stopping and status == "cancelled":
            return self._notice(target, "stopped", "此调用已停止")
        if (was_unconfirmed or execution_id in self.choosing or execution_id in self.waiting
                or execution_id in self.stopping or execution_id in self.approved):
            return self._notice(target, "settled", "此调用已结束")
        return None


def advance_queued_guidance(
    values: Iterable[Any], *, tool_batch: int, batch_dispatch_times: dict[str, int],
    async_execution_ids: set[str], integration: IntegrationStore, runtime: ToolRuntime,
    delayed: list[tuple[int, GuidanceInput]], interrupts: list[InterruptGuidance],
    mailbox: GuidanceMailbox | None = None, ensure_owner: Callable[[], None] | None = None,
) -> Iterable[RunEvent]:
    """Bind new interrupts to their foreground batch and advance pending handoffs."""
    new_interrupts = []
    for raw in values:
        item = normalize_guidance(raw)
        if item is None:
            continue
        if item.mode == "background":
            delayed.append((tool_batch, item))
        else:
            item.id = item.id or "guidance_" + uuid4().hex
            new_interrupts.append(InterruptGuidance(item))
    interrupts.extend(new_interrupts)
    # An offer cannot detach a call that had not been dispatched yet.
    # Legacy bare strings have no handoff scope.
    scoped_interrupts = [entry for entry in new_interrupts if entry.item._offer_order]
    if scoped_interrupts and batch_dispatch_times:
        targets = {tool["id"]: tool for tool in integration.live_executions()
                   if tool["id"] in batch_dispatch_times and tool["id"] not in async_execution_ids}
        claimed = {key for entry in interrupts for key in entry.targets}
        for entry in scoped_interrupts:
            # Compare dispatch order, not wall time: Windows CPython before 3.13
            # has a 15.6 ms monotonic tick, which would collapse both sides.
            entry.targets = {key: target for key, target in targets.items()
                             if key not in claimed and batch_dispatch_times[key] <= entry.item._offer_order}
            claimed.update(entry.targets)
    for entry in interrupts:
        if entry.targets:
            yield from entry.advance(runtime, mailbox, ensure_owner)


@dataclass(slots=True)
class PreparedGuidance:
    messages: list[dict[str, Any]] = field(default_factory=list)
    inputs: list[GuidanceInput] = field(default_factory=list)
    uploaded_descriptors: list[dict[str, Any]] = field(default_factory=list)
    history_details: list[dict[str, Any]] = field(default_factory=list)
    direct_asset_ids: set[str] = field(default_factory=set)


def _descriptor_key(value: dict[str, Any]) -> str:
    return str(value.get("asset_id") or "").strip()


def prepare_guidance(
    values: Iterable[Any],
    *,
    root: Path,
    user: str,
    session_id: str,
    source: str = "",
    config: dict[str, Any],
    runtime_provider: dict[str, Any],
    provider: Any,
    cancel_event: Any = None,
    known_descriptors: Iterable[dict[str, Any]] = (),
    remote_assets: dict[str, str] | None = None,
) -> PreparedGuidance:
    """Validate and turn guidance envelopes into provider messages.

    The same rules as the initial Web input are used: images can be sent to a
    capable Chat/Kemo model, Kemo can receive other supported media through
    its Asset API, and unsupported media remains available to the multimodal
    or file tools through the run-scoped descriptor list.
    """

    result = PreparedGuidance()
    known_ids = {
        _descriptor_key(item)
        for item in known_descriptors
        if isinstance(item, dict) and _descriptor_key(item)
    }
    prepared_ids: set[str] = set()
    remote_assets = remote_assets if remote_assets is not None else {}

    for raw in values:
        item = normalize_guidance(raw)
        if item is None:
            continue
        descriptors = [
            dict(value)
            for value in item.uploaded_files
            if isinstance(value, dict)
        ]
        resolver = RunAssetResolver(root, user, descriptors)
        verified_descriptors: list[dict[str, Any]] = []
        for descriptor in descriptors:
            asset_id = _descriptor_key(descriptor)
            if not asset_id:
                raise AttachmentError("运行中引导附件缺少 asset_id")
            media_kind = str(descriptor.get("media_kind") or "file")
            # Revalidate every kind, including files that will only be exposed
            # to a tool.  This prevents a queued envelope from smuggling an
            # arbitrary path after the upload has been removed or replaced.
            _, verified = resolver.local_asset(asset_id, expected_kind=media_kind)
            verified_descriptors.append(copy.deepcopy(verified))

        verified_descriptors = retain_media_descriptors(
            root, user, verified_descriptors, source=source, session_id=session_id,
            ttl_seconds=media_asset_ttl_seconds(config),
        )
        image_descriptors = [
            value
            for value in verified_descriptors
            if str(value.get("media_kind") or "") == "image"
            or bool(value.get("is_image"))
        ]
        vision_route: str | None = None
        if image_descriptors:
            vision_route = select_vision_route(
                config,
                runtime_provider,
                provider,
                cancel_event=cancel_event,
            )

        provider_media: list[
            ImageContent | AudioContent | VideoContent | FileContent
        ] = []
        direct_asset_ids: set[str] = set()
        if image_descriptors and vision_route == "main":
            if str(runtime_provider.get("type") or "") == "chat":
                provider_media.extend(
                    resolver.image_content(str(value["asset_id"]), provider="chat")
                    for value in image_descriptors
                )
                direct_asset_ids.update(
                    str(value["asset_id"]) for value in image_descriptors
                )

        if verified_descriptors and str(runtime_provider.get("type") or "") == "kemo":
            upload_asset = getattr(provider, "upload_asset", None)
            wait_asset_ready = getattr(provider, "wait_asset_ready", None)
            for value in verified_descriptors:
                asset_id = _descriptor_key(value)
                media_kind = str(value.get("media_kind") or "file")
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
                if not should_direct:
                    continue
                if not callable(upload_asset) or not callable(wait_asset_ready):
                    raise ProviderError("Kemo Provider 未实现完整多模态 Asset 客户端")
                remote_id = remote_assets.get(asset_id)
                if not remote_id:
                    path, checked = resolver.local_asset(
                        asset_id,
                        expected_kind=media_kind,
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
                            checksum_sha256=str(checked["checksum_sha256"]),
                            mime_type=str(checked["mime_type"]),
                            cancel_event=cancel_event,
                        )
                        remote = wait_asset_ready(remote, cancel_event=cancel_event)
                    remote_id = str(getattr(remote, "id"))
                    remote_assets[asset_id] = remote_id
                    retain_media_aliases(
                        root, user, {remote_id: asset_id}, source=source, session_id=session_id,
                    )
                provider_media.append(
                    resolver.remote_content(
                        asset_id,
                        remote_asset_id=remote_id,
                    )
                )
                direct_asset_ids.add(asset_id)

        context = uploaded_file_context(
            {"uploaded_files": verified_descriptors},
            vision_route=vision_route,
            direct_asset_ids=direct_asset_ids,
            file_understanding=(
                runtime_provider.get("type") == "kemo"
                and bool(str((config.get("multimodal_models") or {}).get("file_understanding") or "").strip())
            ),
        )
        label = item.text.strip() or "请处理本次新增的输入资产。"
        text = f"[运行中引导]\n- {label}"
        if context:
            text += context
        blocks: list[Any] = [TextContent(text=text)]
        blocks.extend(provider_media)
        result.messages.append(
            {"role": "user", "content": content_for_message(blocks)}
        )
        safe_attachments = history_attachment_descriptors(verified_descriptors)
        acknowledged = GuidanceInput(
            id=item.id,
            text=item.text,
            uploaded_files=safe_attachments,
            mode=item.mode,
        )
        result.inputs.append(acknowledged)
        result.history_details.append(acknowledged.history_detail())
        result.direct_asset_ids.update(direct_asset_ids)
        for descriptor in verified_descriptors:
            key = _descriptor_key(descriptor)
            if key and key not in known_ids and key not in prepared_ids:
                result.uploaded_descriptors.append(descriptor)
                prepared_ids.add(key)

    return result
