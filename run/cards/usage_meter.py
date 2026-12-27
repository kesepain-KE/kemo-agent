"""Host-only attribution attached to a provider instance, never to the wire request."""
from __future__ import annotations

from collections import OrderedDict
import copy
from dataclasses import replace
import logging
import sqlite3

from provider.protocol.models import KemoResponse, KemoResponseBatch
from provider.token_usage import complete_usage
from run.cards.errors import CardError
from run.infra import SchemaMigrationError, record_provider_request, usage_from_dict
from run.cards.usage import ReceiptSnapshot, counts, identity, record, record_tool, usage_writer

log = logging.getLogger(__name__)


class MeteredProvider:
    """Only inference has a receipt. Capability probes, uploads and polling are not new requests."""

    def __init__(self, provider, root, user, scope, *, live=None):
        self.provider, self.live = provider, live
        self.root, self.user, self.scope = root, user, scope
        # Bounded, provider-local snapshots bridge cleanup during streaming or
        # polling without persisting request identifiers beyond retention.
        self._recent: OrderedDict[str, ReceiptSnapshot] = OrderedDict()

    def __getattr__(self, name):
        return getattr(self.provider, name)

    def write(self, request, usage, state):
        # Only retry the idempotent receipt, never create() or the live tool.
        for attempt in range(2):
            try:
                self._write(request, usage, state)
                return
            except (sqlite3.Error, OSError, OverflowError, SchemaMigrationError, CardError, ValueError, TypeError) as exc:
                if not attempt and isinstance(exc, sqlite3.OperationalError) and getattr(
                    exc, "sqlite_errorcode", None
                ) in (None, 5, 6):
                    continue
                if self.live:
                    self.live[1]["accounting_incomplete"] = True
                log.exception("Token 计量写入失败，不重放推理")
                return

    def _write(self, request, usage, state):
        data = usage if isinstance(usage, dict) else (
            usage.model_dump(mode="json", exclude_none=True) if usage is not None else {}
        )
        event, values = identity("request", request.request_id), counts(data)
        with usage_writer(self.root, self.user, background=not self.scope.key) as db:
            owner = record(db, self.scope, event, "request", values, model=request.model,
                           state=state, previous=self._recent.get(event))
            # The live checkpoint is a replacement (not a second receipt).
            # Keep it in the same commit, and never let a late callback reopen a turn.
            if owner and self.live and data and db.execute(
                "SELECT 1 FROM card_integrations WHERE integration_id=? AND response_closed=0",
                (self.scope.turn,),
            ).fetchone():
                integration, prior = self.live
                snapshot = copy.deepcopy(prior)
                record_provider_request(snapshot, usage_from_dict(data))
                integration.update_usage(snapshot, transaction=db)
        if owner is not None:
            self._recent[event] = ReceiptSnapshot(state, values, owner)
            self._recent.move_to_end(event)
            if len(self._recent) > 32:
                self._recent.popitem(last=False)

    def failure(self, request, error):
        failed = getattr(error, "failed_usage", None)
        if isinstance(failed, dict) or hasattr(failed, "model_dump"):
            self.write(request, failed, "partial")
        else:
            self.write(request, None, "unknown")

    def create(self, request, **kwargs):
        try:
            response = self.provider.create(request, **kwargs)
        except Exception as error:
            self.failure(request, error)
            raise
        if isinstance(response, (KemoResponse, KemoResponseBatch)) and response.request_id == request.request_id:
            completed = complete_usage(request, response)
            self.observe(request, completed)
            return completed
        self.write(request, None, "unknown")
        return response

    def observe(self, request, response):
        details = getattr(response, "incomplete_details", None)
        self.write(request, response.usage, "partial" if getattr(details, "reason", None) == "running" else "final")

    def tool_started(self, call, *, execution_id: str = ""):
        try:
            with usage_writer(self.root, self.user, background=not self.scope.key) as db:
                record_tool(db, self.scope, call.name, call.call_id, execution_id=execution_id)
        except (sqlite3.Error, OSError, OverflowError, SchemaMigrationError, ValueError, TypeError):
            log.exception("工具计量写入失败，仍按原流程执行工具")


def for_purpose(provider, purpose):
    if not isinstance(provider, MeteredProvider):
        return provider
    return MeteredProvider(provider.provider, provider.root, provider.user, replace(provider.scope, purpose=purpose))


def observe_poll(provider, request, response):
    if isinstance(provider, MeteredProvider):
        provider.observe(request, response)
