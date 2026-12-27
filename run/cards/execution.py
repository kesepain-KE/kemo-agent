"""Durable execution truth, not a second historical store or a round model."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import nullcontext
from typing import Any
from uuid import uuid4

from run.cards.diagnostics import FIELD, iter_request_diagnostics, read_diagnostic_records, separate_diagnostics
from run.cards.errors import CardConflictError
from run.cards.usage import Scope, legacy_turn, record_tool
from run.cards.models import Card, json_text, session_key, utc_now
from run.cards.store import CardStore

_OWNER = uuid4().hex
_RECOVERABLE = (
    "(i.response_closed=0 OR (EXISTS(SELECT 1 FROM card_tool_executions t "
    "WHERE t.integration_id=i.integration_id AND t.execution_live=1) "
    "AND coalesce(json_extract(i.record_json,'$.recovery.tools_detached'),0)=0))"
)
_RECOVERY_OWNER_FIELDS = ("owner_pid", "owner_token", "generation")


class IntegrationStore:
    """One integration owns a session until its response and executions close."""

    def __init__(self, store: CardStore, source: str, session_id: str, integration_id: str,
                 *, root_execution_id: str = ""):
        self.store, self.source, self.session_id = store, source, session_id
        self.id, self.key = integration_id, session_key(source, session_id)
        self.generation = ""
        self.metered = False
        self.root_execution_id = str(root_execution_id or "")

    @property
    def usage_scope(self):
        return Scope(
            self.key, self.generation, self.id,
            task=self.root_execution_id, root=self.root_execution_id,
        )

    def _legacy_usage(self, db, record, now, *, closed):
        # Importers and legacy callers can provide only an aggregate. A live
        # request-metered integration must never add its own roll-up as well.
        if self.store._store_path is None and not self.metered and not db.execute(
            "SELECT 1 FROM usage_events WHERE session_key=? AND integration_id=? AND kind='request' LIMIT 1",
            (self.key, self.id),
        ).fetchone():
            legacy_turn(db, self.usage_scope, record.get("usage"), now, closed=closed)

    @staticmethod
    def _owner_lost(row) -> bool:
        from run.infra import process_identity_matches, process_snapshot
        if row["owner_pid"] == os.getpid() and row["owner_token"] == _OWNER:
            return False
        expected = json.loads(row["record_json"]).get("owner_identity") or {}
        try:
            observed = process_snapshot(row["owner_pid"])
        except (OSError, ValueError):
            return False
        return process_identity_matches(
            observed,
            process_started_at=expected.get("process_started_at", ""),
        ) is False

    @staticmethod
    def _decision_resumable(db, row) -> bool:
        record = json.loads(row["record_json"])
        if row["response_closed"] or record.get("decision_stop_requested") or not record.get("decision_checkpoint"):
            return False
        executions = db.execute(
            "SELECT original_call,execution_live,last_result_seq FROM card_tool_executions "
            "WHERE integration_id=?", (row["integration_id"],),
        ).fetchall()
        question = False
        for execution in executions:
            call = json.loads(execution["original_call"])
            native = call["name"] == "user_decision" and call["arguments"].get("action") == "ask"
            if execution["execution_live"] and not native:
                return False  # Unknown external effects keep their existing fence.
            if native and (execution["execution_live"] or (
                execution["last_result_seq"] or 0
            ) > row["acknowledged_seq"]):
                question = True
        return question

    def checkpoint_decisions(self, request: dict) -> None:
        with self.store.db(write=True) as db:
            row = self._row(db)
            record = json.loads(row["record_json"])
            record["decision_checkpoint"] = {
                key: request[key] for key in (
                    "run_id", "_agent_root_task_id", "_task_plan_id",
                    "_task_plan_step_id", "_task_plan_mode",
                ) if request.get(key)
            }
            # Even callers without a run_id need an explicit checkpoint marker.
            record["decision_checkpoint"]["stream"] = bool(request.get("stream"))
            if request.get("_package_reference_snapshots"):
                record["decision_checkpoint"]["_has_package_references"] = True
            db.execute("UPDATE card_integrations SET record_json=? WHERE integration_id=?",
                       (json_text(record), self.id))

    def resume_decisions(self) -> dict[str, Any]:
        """Claim a lost native wait without replaying any tool invocation."""
        from run.infra import process_snapshot
        with self.store.db() as db:
            observed = self._row(db)
        if not self._owner_lost(observed):
            raise CardConflictError("该整合仍有宿主或未确认的工具执行，不能自动恢复")
        identity = process_snapshot(os.getpid())
        with self.store.db(write=True) as db:
            row = self._row(db)
            if (any(row[key] != observed[key] for key in _RECOVERY_OWNER_FIELDS)
                    or not self._decision_resumable(db, row)):
                raise CardConflictError("该整合仍有宿主或未确认的工具执行，不能自动恢复")
            record = json.loads(row["record_json"])
            record["owner_identity"] = identity
            db.execute(
                "UPDATE card_integrations SET owner_pid=?,owner_token=?,status='resuming',"
                "model_request_inflight=0,continuation_required=1,record_json=?,updated_at=? "
                "WHERE integration_id=?",
                (os.getpid(), _OWNER, json_text(record), utc_now(), self.id),
            )
            self.generation = row["generation"]
            self.root_execution_id = str(
                record.get("root_execution_id")
                or (record.get("decision_checkpoint") or {}).get("_agent_root_task_id")
                or self.root_execution_id
            )
            return record

    def start(self) -> dict[str, Any]:
        state = self.store.ensure_session(self.source, self.session_id)
        self.generation = state["generation"]
        self.recover_interrupted()
        from run.infra import process_snapshot
        owner_identity = process_snapshot(os.getpid())
        with self.store.db(write=True) as db:
            current = db.execute("SELECT lifecycle,generation FROM card_sessions WHERE session_key=?",
                                 (self.key,)).fetchone()
            self.store._require_open(current)
            if current["generation"] != self.generation:
                raise CardConflictError("整合所属会话已改变代际")
            pending = db.execute(
                "SELECT 1 FROM card_integrations i WHERE i.session_key=? AND "
                "(i.response_closed=0 OR EXISTS(SELECT 1 FROM card_tool_executions t "
                "WHERE t.integration_id=i.integration_id AND t.execution_live=1 AND NOT "
                "(t.status='interrupted_unknown' AND "
                "coalesce(json_extract(i.record_json,'$.recovery.tools_detached'),0)=1)))",
                (self.key,),
            ).fetchone()
            if pending:
                raise CardConflictError("会话仍有未关闭的整合或未实际退出的工具；不重复执行未知副作用")
            now = utc_now()
            initial_record: dict[str, Any] = {"owner_identity": owner_identity}
            if self.root_execution_id:
                initial_record["root_execution_id"] = self.root_execution_id
            db.execute(
                "INSERT INTO card_integrations(integration_id,session_key,generation,"
                "owner_pid,owner_token,record_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (self.id, self.key, self.generation, os.getpid(), _OWNER,
                 json_text(initial_record), now, now),
            )
        return state

    @staticmethod
    def interrupted_candidates(store, source, *, after, limit):
        with store.db() as db:
            return db.execute(
                "SELECT s.session_key,s.session_id FROM card_sessions s "
                "WHERE s.source=? AND s.lifecycle='open' AND s.session_key>? AND EXISTS("
                "SELECT 1 FROM card_integrations i WHERE i.session_key=s.session_key "
                f"AND i.generation=s.generation AND i.owner_token!=? AND {_RECOVERABLE}) "
                "ORDER BY s.session_key LIMIT ?", (source, after, _OWNER, limit),
            ).fetchall()

    def recover_interrupted(self) -> list[str]:
        """Only a confirmed lost process can retire its abandoned response.

        Unknown side effects remain recorded without replay. Their incomplete
        tool cards retire from VIEW, allowing a new integration to continue.
        A dead coordinator is not proof that an isolated child exited.
        """
        sql = ("SELECT i.* FROM card_integrations i JOIN card_sessions s USING(session_key) "
               "WHERE s.session_key=? AND s.lifecycle='open' AND s.generation=i.generation AND "
               f"{_RECOVERABLE}")
        with self.store.db() as db:
            rows = db.execute(sql, (self.key,)).fetchall()
        lost = [row for row in rows if self._owner_lost(row)]
        if not lost:
            return []
        recovered = []
        with self.store.db(write=True) as db:
            for observed in lost:
                row = db.execute(sql + " AND i.integration_id=?",
                                 (self.key, observed["integration_id"])).fetchone()
                if row is None or any(row[key] != observed[key] for key in _RECOVERY_OWNER_FIELDS):
                    continue
                record = json.loads(row["record_json"])
                if self._decision_resumable(db, row):
                    # A user question has no orphan process or unknown external
                    # effect. The recovery worker claims this same integration.
                    continue
                executions = db.execute("SELECT * FROM card_tool_executions WHERE integration_id=? "
                                         "AND execution_live=1",
                                         (row["integration_id"],)).fetchall()
                retired_tokens = 0
                for execution in executions:
                    self.store.append(
                        self.source, self.session_id, row["integration_id"], "tool_result", {
                            "tool_call_id": execution["tool_call_id"], "execution_id": execution["execution_id"],
                            "original_call": json.loads(execution["original_call"]),
                            "execution": {"status": "interrupted_unknown", "execution_live": True},
                            "result": {"ok": False, "error": {"code": "owner_lost",
                                       "message": "宿主已退出；副作用与隔离执行状态未知，不自动重放"}},
                        }, tool_call_id=execution["tool_call_id"],
                        event_key=f"{execution['execution_id']}:owner_lost", transaction=db)
                    # Keep RAW and the self-contained unknown-result notice.
                    # Pending native calls/notices must not reach another request.
                    parameters = (self.key, row["integration_id"], execution["tool_call_id"],
                                  f"{execution['execution_id']}:owner_lost")
                    predicate = ("session_key=? AND integration_id=? AND tool_call_id=? "
                                 "AND event_key IS NOT ? AND token_active=1 "
                                 "AND view_kind IN ('tool_call','tool_result')")
                    retired_tokens += db.execute(
                        "SELECT coalesce(sum(view_tokens),0) FROM context_cards WHERE " + predicate,
                        parameters,
                    ).fetchone()[0]
                    db.execute("UPDATE context_cards SET token_active=0,view_revision=view_revision+1 "
                               "WHERE " + predicate, parameters)
                    db.execute("UPDATE card_tool_executions SET status='interrupted_unknown' "
                               "WHERE execution_id=?", (execution["execution_id"],))
                if retired_tokens:
                    db.execute("UPDATE card_sessions SET active_tokens=active_tokens-?,"
                               "view_epoch=view_epoch+1,updated_at=? WHERE session_key=?",
                               (retired_tokens, utc_now(), self.key))
                record.update(recovery={"reason": "owner_lost", "unknown_executions": len(executions),
                                        "replay_permitted": False, "tools_detached": True,
                                        "observed_at": utc_now()})
                # A previously closed partial/cancelled response keeps its true
                # terminal status/time. Recovery describes the orphan execution,
                # not a second fabricated response completion.
                db.execute(
                    "UPDATE card_integrations SET response_closed=1,model_request_inflight=0,"
                    "status=?,continuation_required=0,record_json=?,updated_at=? WHERE integration_id=?",
                    (row["status"] if row["response_closed"] else "failed", json_text(record),
                     row["updated_at"] if row["response_closed"] else utc_now(), row["integration_id"]),
                )
                recovered.append(row["integration_id"])
        return recovered

    def _row(self, db):
        row = db.execute("SELECT * FROM card_integrations WHERE integration_id=?", (self.id,)).fetchone()
        if row is None or row["session_key"] != self.key:
            raise CardConflictError("整合身份不存在或不属于当前会话")
        state = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (self.key,)).fetchone()
        self.store._require_open(state)
        if state["generation"] != row["generation"]:
            raise CardConflictError("整合所属会话已改变代际")
        return row

    def request_diagnostics(self):
        """Read full fingerprints on demand; closed sessions remain inspectable."""
        with self.store.inspect() as db:
            if db is None:
                raise CardConflictError("运行诊断所属数据库不存在")
            row = db.execute(
                "SELECT i.record_json FROM card_integrations i JOIN card_sessions s USING(session_key) "
                "WHERE i.integration_id=? AND i.session_key=? AND i.generation=s.generation "
                "AND s.lifecycle!='deleted'", (self.id, self.key),
            ).fetchone()
            if row is None:
                raise CardConflictError("运行诊断不存在或不属于当前会话")
            records = read_diagnostic_records(db, self.id, json.loads(row[0]))
        return iter_request_diagnostics(records)

    def require_dependency_owner(self, generation, *, tool_call_id="", child_live=False):
        """Validate a Web dependency before publishing its ledger/job record."""
        from run.cards.schema import read_connection
        with read_connection(self.store.root, self.store.user) as db:
            if db is None:
                raise CardConflictError("后台依赖没有可核对的会话登记")
            row = self._row(db)
            if row["generation"] != generation:
                raise CardConflictError("依赖所属会话已改变代际")
            if not row["response_closed"] or child_live:
                return
            if tool_call_id and db.execute(
                "SELECT 1 FROM card_tool_executions WHERE integration_id=? AND tool_call_id=? "
                "AND execution_live=1 AND status!='interrupted_unknown'", (self.id, tool_call_id),
            ).fetchone():
                return
            raise CardConflictError("整合已关闭且没有活跃执行，不能登记新依赖")

    def request_started(
        self, *, context_window: dict[str, Any] | None = None,
        context_recheck: tuple[int, int] | None = None,
    ) -> None:
        with self.store.db(write=True) as db:
            row = self._row(db)
            if row["response_closed"] or row["model_request_inflight"]:
                raise CardConflictError("不能向已关闭整合或正在请求的整合重复发送模型请求")
            encoded = None
            if context_window is not None:
                record = json.loads(row["record_json"])
                record["context_window"] = context_window
                if context_recheck is None:
                    record.pop("context_recheck", None)
                else:
                    record["context_recheck"] = context_recheck
                encoded = json_text(record)
            db.execute("UPDATE card_integrations SET model_request_inflight=1,status='running',"
                       "continuation_required=1,record_json=coalesce(?,record_json),updated_at=? "
                       "WHERE integration_id=?", (encoded, utc_now(), self.id))

    def request_finished(self, *, accepted_seq: int | None = None,
                         continuation_required: bool = False, transaction=None) -> None:
        with (nullcontext(transaction) if transaction is not None else self.store.db(write=True)) as db:
            row = self._row(db)
            seq = row["acknowledged_seq"] if accepted_seq is None else accepted_seq
            last_seq = db.execute("SELECT last_seq FROM card_sessions WHERE session_key=?",
                                  (self.key,)).fetchone()[0]
            if not row["acknowledged_seq"] <= seq <= last_seq:
                raise CardConflictError("模型只能确认本次已接受请求快照实际覆盖的序号")
            db.execute("UPDATE card_integrations SET model_request_inflight=0,acknowledged_seq=?,"
                       "continuation_required=?,updated_at=? WHERE integration_id=?",
                       (seq, int(continuation_required), utc_now(), self.id))

    def update_usage(self, usage: dict[str, Any], *, transaction=None) -> None:
        """Replace the live integration snapshot; usage updates are not deltas."""
        with (nullcontext(transaction) if transaction is not None else self.store.db(write=True)) as db:
            row = self._row(db)
            if row["response_closed"]:
                raise CardConflictError("整合已经关闭，不能更新用量")
            record = json.loads(row["record_json"])
            if record.get("usage") == usage:
                return
            record["usage"] = usage
            self._legacy_usage(db, record, utc_now(), closed=False)
            db.execute("UPDATE card_integrations SET record_json=?,updated_at=? WHERE integration_id=?",
                       (json_text(record), utc_now(), self.id))

    def continuation(self, required: bool) -> None:
        with self.store.db(write=True) as db:
            row = self._row(db)
            if row["response_closed"]:
                raise CardConflictError("不能恢复已关闭的整合")
            if row["continuation_required"] == int(required):
                return
            db.execute("UPDATE card_integrations SET continuation_required=?,updated_at=? "
                       "WHERE integration_id=?", (int(required), utc_now(), self.id))

    def register_tool(
        self, tool_call_id: str, original_call: dict[str, Any], *,
        planned: bool = False, synthetic: bool = False, transaction=None,
    ) -> tuple[dict, bool]:
        """Registration + call RAW + initial VIEW are one transaction."""
        if planned and synthetic:
            raise ValueError("合成回执不能登记为待派发工具")
        launched = not (planned or synthetic)
        serialized = json_text(original_call)
        with (nullcontext(transaction) if transaction is not None else self.store.db(write=True)) as db:
            row = self._row(db)
            if row["response_closed"]:
                raise CardConflictError("整合已关闭，不能启动新工具")
            existing = db.execute(
                "SELECT * FROM card_tool_executions WHERE integration_id=? AND tool_call_id=?",
                (self.id, tool_call_id),
            ).fetchone()
            if existing:
                if existing["original_call"] != serialized:
                    raise CardConflictError("同一工具调用 ID 对应不同参数，拒绝重放")
                return dict(existing), False
            execution_id, now = "exec_" + uuid4().hex, utc_now()
            db.execute(
                "INSERT INTO card_tool_executions(execution_id,integration_id,tool_call_id,"
                "original_call,status,started_at) VALUES(?,?,?,?,?,?)",
                (execution_id, self.id, tool_call_id, serialized,
                 "planned" if planned else "running", now if launched else ""),
            )
            self.store.append(
                self.source, self.session_id, self.id, "tool_call",
                {**original_call, "tool_call_id": tool_call_id, "execution_id": execution_id},
                tool_call_id=tool_call_id, event_key=f"{execution_id}:call",
                expected_generation=row["generation"], transaction=db,
            )
            if launched and self.store._store_path is None:
                # Only the receipt is optional. Never dispatch if the enclosing
                # transaction or the rollback of its partial projections failed.
                db.execute("SAVEPOINT tool_meter")
                try:
                    record_tool(db, self.usage_scope, original_call.get("name") or "unknown",
                                tool_call_id, at=now, verified=True, execution_id=execution_id)
                except (sqlite3.Error, ValueError, TypeError, OverflowError, OSError):
                    if not db.in_transaction:
                        raise
                    db.execute("ROLLBACK TO tool_meter")
                    logging.getLogger(__name__).exception("工具计量写入失败，保留执行登记")
                db.execute("RELEASE tool_meter")
            execution = db.execute("SELECT * FROM card_tool_executions WHERE execution_id=?",
                                   (execution_id,)).fetchone()
            return dict(execution), True

    def start_registered_tool(self, execution_id: str) -> None:
        with self.store.db(write=True) as db:
            row = self._row(db)
            if row["response_closed"] or db.execute(
                "UPDATE card_tool_executions SET status='running',started_at=? WHERE "
                "execution_id=? AND integration_id=? AND status='planned' AND execution_live=1",
                (utc_now(), execution_id, self.id),
            ).rowcount != 1:
                raise CardConflictError("工具没有待启动的执行登记，拒绝重复执行")

    def tool_result(
        self, execution_id: str, result: Any, *, status: str, duration_ms: int,
        execution_live: bool = False, transaction=None,
    ):
        with (nullcontext(transaction) if transaction is not None else self.store.db(write=True)) as db:
            row = self._row(db)
            if status == "handed_off" and (
                execution_live or row["response_closed"] or row["generation"] != self.generation
                or row["owner_pid"] != os.getpid() or row["owner_token"] != _OWNER
            ):
                raise CardConflictError("原整合已关闭或不再拥有该执行，拒绝工具移交")
            execution = db.execute(
                "SELECT * FROM card_tool_executions WHERE execution_id=? AND integration_id=?",
                (execution_id, self.id),
            ).fetchone()
            if execution is None:
                raise CardConflictError("结果没有对应的工具执行登记")
            event_key = (f"{execution_id}:running_notice:{status}" if execution_live
                         else f"{execution_id}:result")
            payload = {
                "tool_call_id": execution["tool_call_id"], "execution_id": execution_id,
                "original_call": json.loads(execution["original_call"]),
                "execution": {"status": status, "duration_ms": max(0, int(duration_ms)),
                              "execution_live": bool(execution_live)},
                "result": result,
            }
            if not execution["execution_live"]:
                old = db.execute("SELECT * FROM context_cards WHERE session_key=? AND event_key=?",
                                 (self.key, event_key)).fetchone()
                if old is None or old["raw_payload"] != json_text(payload):
                    raise CardConflictError("已退出的工具执行不能被另一份结果覆盖")
                return Card.from_row(old)
            card = self.store.append(
                self.source, self.session_id, self.id, "tool_result", payload,
                tool_call_id=execution["tool_call_id"], event_key=event_key,
                expected_generation=row["generation"], transaction=db,
            )
            db.execute("UPDATE card_tool_executions SET status=?,execution_live=?,"
                       "last_result_seq=?,finished_at=? WHERE execution_id=?",
                       (status, int(execution_live), card.seq,
                        None if execution_live else utc_now(), execution_id))
            return card

    def publish_running_notice(self, execution_id: str, *, status: str = "running",
                               result: dict[str, Any] | None = None):
        """Durably hand a still-running tool to the next model request."""
        if not status or status in {"completed", "failed", "cancelled"}:
            raise ValueError("Running notices require a non-terminal status")
        with self.store.db(write=True) as db:
            row = self._row(db)
            execution = db.execute(
                "SELECT * FROM card_tool_executions WHERE execution_id=? AND integration_id=?",
                (execution_id, self.id),
            ).fetchone()
            if execution is None:
                raise CardConflictError("运行中通知没有对应的工具执行登记")
            if not execution["execution_live"]:
                return None
            original = json.loads(execution["original_call"])
            event_key = f"{execution_id}:running_notice:{status}"
            old = db.execute(
                "SELECT * FROM context_cards WHERE session_key=? AND event_key=?",
                (self.key, event_key),
            ).fetchone()
            if old is not None:
                return Card.from_row(old)
            payload = {
                "tool_call_id": execution["tool_call_id"], "execution_id": execution_id,
                "original_call": original,
                "execution": {"status": status, "execution_live": True},
                "result": result if result is not None else {"ok": True, "accepted": True},
            }
            card = self.store.append(
                self.source, self.session_id, self.id, "tool_result", payload,
                tool_call_id=execution["tool_call_id"], event_key=event_key,
                expected_generation=row["generation"], transaction=db,
            )
            db.execute(
                "UPDATE card_tool_executions SET status=?,last_result_seq=? WHERE execution_id=?",
                (status, card.seq, execution_id),
            )
            return card

    def missing_receipts(self, execution_ids: list[str]) -> list[str]:
        if not execution_ids:
            return []
        placeholders = ",".join("?" for _ in execution_ids)
        with self.store.db() as db:
            self._row(db)
            rows = db.execute(
                f"SELECT execution_id,last_result_seq FROM card_tool_executions "
                f"WHERE integration_id=? AND execution_id IN ({placeholders})",
                (self.id, *execution_ids),
            ).fetchall()
        received = {row["execution_id"] for row in rows if row["last_result_seq"] is not None}
        return [execution_id for execution_id in execution_ids if execution_id not in received]

    def tool_execution_status(self, execution_id: str) -> str | None:
        with self.store.db() as db:
            self._row(db)
            row = db.execute(
                "SELECT status FROM card_tool_executions "
                "WHERE integration_id=? AND execution_id=?",
                (self.id, execution_id),
            ).fetchone()
        return str(row["status"]) if row else None

    def pending(self, *, after_seq: int | None = None) -> tuple[int, int]:
        with self.store.db() as db:
            row = self._row(db)
            acknowledged_seq = row["acknowledged_seq"] if after_seq is None else after_seq
            counts = db.execute(
                "SELECT coalesce(sum(execution_live),0),coalesce(sum(last_result_seq>?),0) "
                "FROM card_tool_executions WHERE integration_id=?",
                (acknowledged_seq, self.id),
            ).fetchone()
        return int(counts[0]), int(counts[1])

    def live_executions(self) -> list[dict[str, Any]]:
        with self.store.db() as db:
            self._row(db)
            rows = db.execute(
                "SELECT execution_id,tool_call_id,original_call,status FROM card_tool_executions "
                "WHERE integration_id=? AND execution_live=1 ORDER BY started_at,execution_id",
                (self.id,),
            ).fetchall()
            return [{"id": row["execution_id"], "tool_call_id": row["tool_call_id"],
                     "agent": "tool", "name": json.loads(row["original_call"]).get("name", ""),
                     "status": row["status"], "execution_live": True} for row in rows]

    def phase(self, status: str) -> None:
        if status not in {"running", "waiting", "resuming", "finalizing"}:
            raise ValueError("Invalid integration phase")
        with self.store.db(write=True) as db:
            if self._row(db)["status"] == status:
                return
            db.execute("UPDATE card_integrations SET status=?,updated_at=? WHERE integration_id=? "
                       "AND response_closed=0", (status, utc_now(), self.id))

    def finish(self, status: str, *, final_payload: dict | None = None,
               metadata: dict | None = None, transaction=None, expected_todo_revision: int | None = None,
               mark_session_idle: bool = False):
        """Completion is a runtime transaction, never inferred from model text."""
        if status not in {"completed", "limited", "partial", "failed", "cancelled"}:
            raise ValueError("Invalid integration terminal state")
        metadata, block = separate_diagnostics(self.id, metadata or {})
        with (nullcontext(transaction) if transaction is not None else self.store.db(write=True)) as db:
            row = self._row(db)
            if row["response_closed"]:
                raise CardConflictError("整合已经关闭")
            record = json.loads(row["record_json"])
            if (expected_todo_revision is not None
                    and (record.get("todo_board") or {}).get("revision", 0) != expected_todo_revision):
                raise CardConflictError("Todo 在提交终态前发生变化")
            if status == "completed":
                pending = db.execute(
                    "SELECT 1 FROM card_tool_executions WHERE integration_id=? AND "
                    "(execution_live=1 OR last_result_seq>?)",
                    (self.id, row["acknowledged_seq"]),
                ).fetchone()
                user_events = db.execute(
                    "SELECT 1 FROM context_cards WHERE session_key=? AND integration_id=? "
                    "AND seq>? AND raw_kind='user_text' LIMIT 1",
                    (self.key, self.id, row["acknowledged_seq"]),
                ).fetchone()
                if row["model_request_inflight"] or row["continuation_required"] or pending or user_events:
                    raise CardConflictError("工具未退出、结果未处理或模型请求未结束，拒绝完成整合")
            card = None
            if final_payload is not None:
                card = self.store.append(
                    self.source, self.session_id, self.id, "agent_text", final_payload,
                    level="final" if status == "completed" else "interim",
                    event_key=f"{self.id}:final", expected_generation=row["generation"],
                    transaction=db,
                )
            metadata = {**record, **metadata}
            self._legacy_usage(db, metadata, utc_now(), closed=True)
            if block:
                metadata.pop(FIELD, None)
                block.insert(db)
            snapshot = db.execute("SELECT last_seq,active_tokens,view_epoch FROM card_sessions "
                                  "WHERE session_key=?", (self.key,)).fetchone()
            metadata["context"] = {**metadata.get("context", {}),
                                   "last_seq": snapshot["last_seq"],
                                   "history_tokens": snapshot["active_tokens"],
                                   "view_epoch": snapshot["view_epoch"]}
            db.execute("UPDATE card_integrations SET status=?,response_closed=1,model_request_inflight=0,"
                       "continuation_required=0,record_json=?,updated_at=? WHERE integration_id=?",
                       (status, json_text(metadata), utc_now(), self.id))
            cron = self.source.startswith("background:cron:")
            if mark_session_idle or cron:
                state = db.execute("SELECT record_json,updated_at FROM card_sessions WHERE session_key=?",
                                   (self.key,)).fetchone()
                record = json.loads(state["record_json"])
                if cron:
                    record["cron_finished_at"] = utc_now()
                if mark_session_idle:
                    record.update(run_state="idle", last_integration=self.id)
                db.execute("UPDATE card_sessions SET record_json=?,updated_at=? WHERE session_key=?",
                           (json_text(record), utc_now() if mark_session_idle else state["updated_at"], self.key))
            return card
