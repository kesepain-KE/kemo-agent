"""会话目录、会话 CRUD 与历史读取领域服务。"""

from __future__ import annotations

import re
import threading
from datetime import date as calendar_date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

if TYPE_CHECKING:
    from web.service import ActiveRun, WebRunService

from run.history import (
    HistoryError,
    HistoryTagNotFound,
    InvalidHistoryTagName,
    InvalidSessionCursor,
    TaggableArchiveNotFound,
    create_history_tag,
    delete_history_tag,
    delete_all_sessions as delete_all_history_sessions,
    delete_session as delete_history_session,
    get_session_tags,
    list_history_tags,
    list_sessions,
    list_sessions_page,
    rename_history_tag,
    rename_session as rename_history_session,
    session_payload,
    set_session_tag,
    withdraw_last_integration as withdraw_history_integration,
)
from run.history import (
    retry_summary as retry_history_summary,
    find_record as find_index_record,
    get_or_reserve_active as get_or_reserve_index_session,
    new_conversation_id,
    reserve_session,
)
from run.history import session_page_cursor
from web.errors import (
    ConflictError,
    HistoryTagNotFoundError,
    InvalidRequestError,
    NotFoundError,
)
from run.history import favorite_count, update_session_marks
from web.services.history import history as _history_impl


def _history_tag_operation(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except HistoryTagNotFound as exc:
        raise HistoryTagNotFoundError(str(exc)) from exc
    except TaggableArchiveNotFound as exc:
        raise NotFoundError(str(exc)) from exc
    except InvalidHistoryTagName as exc:
        raise InvalidRequestError(str(exc)) from exc
    except HistoryError as exc:
        raise ConflictError(str(exc)) from exc


class SessionServiceMixin:
    if TYPE_CHECKING:
        _active_runs: dict[str, ActiveRun]
        _active_runs_lock: threading.RLock
        _other_durable_session_clients_locked = WebRunService._other_durable_session_clients_locked
        _prune_session_leases_locked = WebRunService._prune_session_leases_locked
        _release_durable_session_lease_locked = WebRunService._release_durable_session_lease_locked
        _release_session_lease_locked = WebRunService._release_session_lease_locked
        _session_leases: dict[tuple[str, str, str], dict[str, float]]
        _touch_session_lease_locked = WebRunService._touch_session_lease_locked
        require_client_id = WebRunService.require_client_id
        require_history_source = WebRunService.require_history_source
        require_session_id = WebRunService.require_session_id
        require_session_title = WebRunService.require_session_title
        require_source = WebRunService.require_source
        require_user = WebRunService.require_user
        require_uploaded_files = WebRunService.require_uploaded_files
        root: Path
        summary_waker: Callable[[], None] | None

    def session_lease(
        self,
        user: Any,
        session_id: Any,
        client_id: Any,
        *,
        source: Any = "web",
        lease_sequence: int | None = None,
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        normalized_client = self.require_client_id(client_id, optional=False)
        if lease_sequence is not None:
            from web.services.presence import ordered_presence
            return ordered_presence(self, name, normalized_source, normalized_session,
                                    normalized_client, lease_sequence)
        with self._active_runs_lock:
            clients = self._touch_session_lease_locked(
                name, normalized_source, normalized_session, normalized_client, require_existing=True,
            )
            if normalized_source in {'web', 'app'} and not clients:
                raise NotFoundError('对话不存在、已经结束或已离线清理，请新建对话')
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            "client_id": normalized_client,
            "active_clients": clients,
            "leased": True,
        }

    def release_session_lease(
        self,
        user: Any,
        session_id: Any,
        client_id: Any,
        *,
        source: Any = "web",
        lease_sequence: int | None = None,
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        normalized_client = self.require_client_id(client_id, optional=False)
        if lease_sequence is not None:
            from web.services.presence import ordered_presence
            return ordered_presence(self, name, normalized_source, normalized_session,
                                    normalized_client, lease_sequence, release=True)
        with self._active_runs_lock:
            remaining = self._release_session_lease_locked(
                name, normalized_source, normalized_session, normalized_client
            )
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            "client_id": normalized_client,
            "active_clients": remaining,
            "released": True,
        }

    def sessions(
        self,
        user: Any,
        *,
        source: Any = "web",
        query: Any = "",
        limit: Any = 50,
        before: Any = "",
        archive_date: Any = "",
        favorites_only: bool = False,
        recent_first: bool = False,
        pinned_only: bool = False,
        tag_id: int | None = None,
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_history_source(source, allow_all=True)
        if not isinstance(query, str):
            raise InvalidRequestError("query 必须是字符串")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise InvalidRequestError("limit 必须是 1 到 100 的整数")
        if not isinstance(before, str):
            raise InvalidRequestError("before 必须是字符串")
        if not isinstance(archive_date, str):
            raise InvalidRequestError("date 必须是 YYYY-MM-DD 字符串")
        normalized_date = archive_date.strip()
        if normalized_date:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalized_date):
                raise InvalidRequestError("date 必须使用 YYYY-MM-DD 格式")
            try:
                calendar_date.fromisoformat(normalized_date)
            except ValueError as exc:
                raise InvalidRequestError("date 不是有效的自然日") from exc
        for key, flag in (("favorites_only", favorites_only), ("recent_first", recent_first), ("pinned_only", pinned_only)):
            if not isinstance(flag, bool):
                raise InvalidRequestError(f"{key} 必须是布尔值")
        try:
            sessions, has_more, tag_name = list_sessions_page(
                self.root,
                name,
                normalized_source,
                query=query.strip(),
                limit=limit,
                before_updated_at=before.strip(),
                archive_date=normalized_date,
                favorites_only=favorites_only,
                recent_first=recent_first,
                pinned_only=pinned_only,
                tag_id=tag_id,
            )
        except HistoryTagNotFound as exc:
            raise HistoryTagNotFoundError(str(exc)) from exc
        except InvalidSessionCursor as exc:
            raise InvalidRequestError("历史对话分页游标无效，请重新加载") from exc
        next_cursor = session_page_cursor(sessions[-1], recent_first=recent_first) if has_more and sessions else ""
        return {
            "user": name,
            "source": normalized_source or "all",
            "query": query.strip(),
            "date": normalized_date,
            "favorites_only": favorites_only,
            "favorites_count": favorite_count(self.root, name),
            **({"tag_id": tag_id, "tag_name": tag_name} if tag_id is not None else {}),
            "sessions": sessions,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    def mark_session(
        self, user: Any, session_id: Any, *, source: Any = "web",
        pinned: bool | None = None, favorite: bool | None = None,
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = str(self.require_history_source(source))
        normalized_session = self.require_session_id(session_id)
        if (pinned is None and favorite is None) or any(
            value is not None and not isinstance(value, bool) for value in (pinned, favorite)
        ):
            raise InvalidRequestError("请提供 pinned 或 favorite 布尔值")
        normalized_source = str(normalized_source)
        record = update_session_marks(
            self.root, name, normalized_source, normalized_session,
            pinned=pinned, favorite=favorite,
        )
        if record is None:
            raise NotFoundError(f"会话不存在：{normalized_session}")
        return {"user": name, "source": normalized_source, "session": session_payload(record)}

    def history_tags(self, user: str, *, query: str, limit: int, offset: int) -> dict[str, Any]:
        return list_history_tags(self.root, self.require_user(user), query=query, limit=limit, offset=offset)

    def create_history_tag(self, user: str, name: str) -> dict[str, Any]:
        user = self.require_user(user)
        tag = _history_tag_operation(create_history_tag, self.root, user, name)
        return {"user": user, "tag": tag}

    def rename_history_tag(self, user: str, tag_id: int, name: str) -> dict[str, Any]:
        user = self.require_user(user)
        tag = _history_tag_operation(rename_history_tag, self.root, user, tag_id, name)
        return {"user": user, "tag": tag}

    def delete_history_tag(self, user: str, tag_id: int) -> dict[str, Any]:
        user = self.require_user(user)
        removed = _history_tag_operation(delete_history_tag, self.root, user, tag_id)
        return {"user": user, "tag_id": tag_id, "deleted": True, "removed_links": removed}

    def session_tags(self, user: str, source: str, session_id: str) -> dict[str, Any]:
        user = self.require_user(user)
        normalized_source = self.require_history_source(source)
        assert normalized_source is not None
        session_id = self.require_session_id(session_id)
        return _history_tag_operation(get_session_tags, self.root, user, normalized_source, session_id)

    def set_session_tag(self, user: str, tag_id: int, *, source: str, session_id: str,
                        generation: str, selected: bool) -> dict[str, Any]:
        user = self.require_user(user)
        normalized_source = self.require_history_source(source)
        assert normalized_source is not None
        session_id = self.require_session_id(session_id)
        return _history_tag_operation(
            set_session_tag, self.root, user, normalized_source, session_id, generation, tag_id, selected,
        )

    @staticmethod
    def _interactive_active_key(
        user: str,
        client_id: str = "",
        *,
        source: str = "web",
    ) -> str:
        prefix = "interactive" if source == "web" else source
        return f"{prefix}:{user}:{client_id}" if client_id else f"{prefix}:{user}"

    @staticmethod
    def _index_session_payload(record: dict[str, Any]) -> dict[str, Any]:
        return session_payload(record, chain_default="interactive")

    def active_session(
        self,
        user: Any,
        client_id: Any = "",
        *,
        source: Any = "web",
    ) -> dict[str, Any]:
        """Return or reserve the user's durable interactive session."""

        name = self.require_user(user)
        normalized_client = self.require_client_id(client_id)
        normalized_source = self.require_source(source)
        active_key = self._interactive_active_key(
            name,
            normalized_client,
            source=normalized_source,
        )
        app_session_id = f"app-{uuid4()}" if normalized_source == "app" else None
        record, created = get_or_reserve_index_session(
            self.root,
            name,
            normalized_source,
            active_key,
            preferred_session_id=app_session_id,
            new_session_id=app_session_id,
            reuse_latest=False,
        )
        if normalized_source in {"web", "app"}:
            with self._active_runs_lock:
                active_clients = self._touch_session_lease_locked(
                    name,
                    normalized_source,
                    str(record.get("session_id") or ""),
                    normalized_client,
                )
        else:
            active_clients = 0
        return {
            "user": name,
            "active_key": active_key,
            "created": created,
            "client_id": normalized_client,
            "active_clients": active_clients,
            "session": self._index_session_payload(record),
        }

    def create_session(self, user: Any, client_id: Any = "") -> dict[str, Any]:
        name = self.require_user(user)
        normalized_client = self.require_client_id(client_id)
        with self._active_runs_lock:
            session_id = new_conversation_id()
            active_key = self._interactive_active_key(name, normalized_client)
            record = reserve_session(
                self.root,
                name,
                "web",
                session_id,
                active_key=active_key,
            )
            active_clients = self._touch_session_lease_locked(
                name, "web", session_id, normalized_client
            )
        return {
            "user": name,
            "active_key": active_key,
            "created": True,
            "client_id": normalized_client,
            "active_clients": active_clients,
            "session": self._index_session_payload(record),
        }

    def retry_session_summary(
        self,
        user: Any,
        session_id: Any,
        *,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        existing = find_index_record(
            self.root, name, normalized_source, normalized_session
        )
        if existing is None:
            raise NotFoundError(f"会话不存在：{normalized_session}")
        if existing["lifecycle"] != "closed":
            raise ConflictError("请先结束会话，再重新生成历史摘要")
        record = retry_history_summary(
            self.root,
            name,
            normalized_source,
            normalized_session,
        )
        if record is None:
            raise ConflictError("当前会话没有可重新生成的历史摘要任务")
        if self.summary_waker is not None:
            self.summary_waker()
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            "queued": True,
            "session": self._index_session_payload(record),
        }

    def rename_session(
        self,
        user: Any,
        session_id: Any,
        title: Any,
        *,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        normalized_title = self.require_session_title(title)
        changed = rename_history_session(
            self.root,
            name,
            normalized_source,
            normalized_session,
            normalized_title,
        )
        if changed == 0:
            raise NotFoundError(f"会话不存在：{normalized_session}")
        session = next(
            (
                item
                for item in list_sessions(self.root, name, normalized_source)
                if item.get("session_id") == normalized_session
            ),
            None,
        )
        return {
            "user": name,
            "source": normalized_source,
            "session": session,
        }

    def delete_session(
        self,
        user: Any,
        session_id: Any,
        *,
        source: Any = "web",
        client_id: Any = "",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        normalized_client = self.require_client_id(client_id)
        with self._active_runs_lock:
            self._prune_session_leases_locked()
            if normalized_client:
                self._release_durable_session_lease_locked(
                    name, normalized_source, normalized_session, normalized_client
                )
            lease_clients = self._session_leases.get(
                (name, normalized_source, normalized_session), {}
            )
            other_clients = [
                value for value in lease_clients if value != normalized_client
            ]
            durable_clients = self._other_durable_session_clients_locked(
                name, normalized_source, normalized_session, normalized_client
            )
            other_clients = (
                durable_clients if normalized_source in {"web", "app"}
                else sorted(set([*other_clients, *durable_clients]))
            )
            if other_clients:
                raise ConflictError(
                    f"该对话正在其他 {len(other_clients)} 个页面中使用，暂时不能删除"
                )
            if any(
                active.user == name
                and active.source == normalized_source
                and active.session_id == normalized_session
                for active in self._active_runs.values()
            ):
                raise ConflictError("会话正在运行，结束当前响应后再删除")
            deleted = delete_history_session(
                self.root,
                name,
                normalized_source,
                normalized_session,
            )
            self._session_leases.pop(
                (name, normalized_source, normalized_session), None
            )
        if deleted == 0:
            raise NotFoundError(f"会话不存在：{normalized_session}")
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            "deleted": True,
        }

    def withdraw_integration(
        self,
        user: Any,
        session_id: Any,
        expected_integration_count: Any,
        prompt: Any,
        *,
        expected_integration_id: str,
        uploaded_files: list[str] | None = None,
        upload_checksums: dict[str, str] | None = None,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        if not isinstance(expected_integration_id, str) or not expected_integration_id.strip():
            raise InvalidRequestError("expected_integration_id 必须是非空字符串")
        if isinstance(expected_integration_count, bool) or not isinstance(expected_integration_count, int):
            raise InvalidRequestError("expected_integration_count 必须是正整数")
        if expected_integration_count < 1:
            raise InvalidRequestError("expected_integration_count 必须是正整数")
        if not isinstance(prompt, str):
            raise InvalidRequestError("prompt 必须是字符串")
        # Validate the edited selection before changing VIEW, outside the active-run lock.
        if uploaded_files or upload_checksums:
            self.require_uploaded_files(name, uploaded_files, checksums=upload_checksums)
        with self._active_runs_lock:
            if any(
                active.user == name
                and active.source == normalized_source
                and active.session_id == normalized_session
                for active in self._active_runs.values()
            ):
                raise ConflictError("会话仍在运行，确认上一轮结束后再重新发送")
            try:
                result = withdraw_history_integration(
                    self.root,
                    name,
                    normalized_source,
                    normalized_session,
                    expected_integration_id=expected_integration_id,
                    expected_integration_count=expected_integration_count,
                    expected_prompt=prompt,
                )
            except HistoryError as exc:
                raise ConflictError(str(exc)) from exc
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            **result,
        }

    def delete_all_sessions(
        self,
        user: Any,
        *,
        source: Any = "web",
        client_id: Any = "",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        # This explicit bulk operation is the sole cross-channel mutation.
        # Individual read-only history endpoints do not gain write permission.
        normalized_source = None if source == "all" else self.require_source(source)
        normalized_client = self.require_client_id(client_id)
        with self._active_runs_lock:
            if any(
                active.user == name
                and (normalized_source is None or active.source == normalized_source)
                for active in self._active_runs.values()
            ):
                raise ConflictError("存在正在运行的会话，结束当前响应后再全部删除")
            try:
                deleted_sessions, _ = delete_all_history_sessions(
                    self.root,
                    name,
                    normalized_source,
                    client_id=normalized_client,
                )
            except HistoryError as exc:
                raise ConflictError(str(exc)) from exc
            for key in list(self._session_leases):
                if key[0] == name and (normalized_source is None or key[1] == normalized_source):
                    self._session_leases.pop(key, None)
        return {
            "user": name,
            "source": normalized_source or "all",
            "deleted": True,
            "deleted_sessions": deleted_sessions,
            "raw_preserved": False,
        }

    def history(
        self,
        user: Any,
        session_id: Any,
        *,
        source: Any = "web",
        limit: int | None = None,
        before: int | None = None,
        view: str = "raw",
        integration_id: str | None = None,
        after: int | None = None,
        tool_seq: int | None = None,
    ) -> dict[str, Any]:
        """Compatibility entry point delegated to history aggregation."""

        return _history_impl(
            self,
            user,
            session_id,
            source=source,
            limit=limit,
            before=before,
            view=view, integration_id=integration_id, after=after, tool_seq=tool_seq,
        )
