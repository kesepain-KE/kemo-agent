"""Run-owned Todo and completion evidence, stored with the CardStream integration."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re
from uuid import uuid4

from run.cards import CardConflictError, IntegrationStore, card_read_connection, estimate_tokens, json_text, session_key
from run.config import _contains_reparse_point, user_dir
from run.conversation.guidance import GuidanceMailbox, QueuedGuidance


_ID = re.compile(r"[a-zA-Z0-9_-]{1,40}")
_PAGE = 20
_MAX_ITEMS = 100
_SUPERSEDED = "superseded"
_REASONED_CHANGES = {"block": "blocked", "skip": "skipped", "cancel": "cancelled", "supersede": _SUPERSEDED}


class TodoError(ValueError):
    def __init__(self, message, *, code="todo_invalid_change", suggested_action="correct_arguments"):
        super().__init__(message)
        self.code = code
        self.suggested_action = suggested_action
        self.state = {}

    def detail(self):
        return {"category": "todo_precondition", "code": self.code, "message": str(self),
                "suggested_action": self.suggested_action, **self.state}


@dataclass(frozen=True)
class TodoRequest:
    """Only the host can bind writes to the request that produced the calls."""
    store: TodoStore
    revision: int
    can_create: bool
    last_seq: int
    channel: GuidanceMailbox | QueuedGuidance | None
    delivered: int

    def __call__(self, action, **arguments):
        return self.store.apply(action, request=self, **arguments)

    def guard_delivery(self):
        return self.channel.guard_delivery(self.delivered) if self.channel is not None else nullcontext(True)

    def permits_repeat(self, action, prior):
        if action == "create":
            return not self.can_create  # Return the actual already-mounted precondition.
        revision = prior.get("todo_revision")
        return action == "apply" and type(revision) is int and revision < self.revision


@dataclass(frozen=True)
class Check:
    command: str
    working_dir: str
    shell_type: str
    artifact: str = ""

    def arguments(self):
        return {"command": self.command, "working_dir": self.working_dir, "shell_type": self.shell_type}

    def matches(self, arguments):
        # Do not count a status query, queued receipt, session env, input override
        # or a different interpreter as the configured foreground check.
        legacy_shape = any(
            key in arguments
            for key in ("action", "working_dir", "lifetime", "completion_mode", "pty")
        )
        if not legacy_shape:
            defaults = {"shell_type": "auto", "background": False, "interactive": False}
            allowed = {
                "command", "workdir", "shell_type", "timeout_ms",
                "background", "interactive",
            }
            return (
                set(arguments) <= allowed
                and arguments.get("command") == self.command
                and arguments.get("workdir", "") == self.working_dir
                and all(
                    arguments.get(key, defaults.get(key)) == value
                    for key, value in defaults.items()
                )
                and arguments.get("shell_type", "auto") == self.shell_type
            )
        defaults = {"shell_type": "auto", "action": "run", "background": False,
                    "lifetime": "managed", "completion_mode": "required"}
        return (set(arguments) <= {*self.arguments(), *defaults, "timeout"}
                and all(arguments.get(key, defaults.get(key)) == value
                        for key, value in {**defaults, **self.arguments()}.items()))


@dataclass(frozen=True)
class TodoPolicy:
    enabled: bool
    mode: str
    max_corrections: int
    checks: dict[str, Check]

    @classmethod
    def from_config(cls, config):
        section = config.get("long_task", {})
        values = section.get("todo", {}) if isinstance(section, dict) else None
        if not isinstance(values, dict):
            raise TodoError("long_task.todo 必须是 YAML 对象")
        enabled = values.get("enabled", True)
        mode = values.get("mode", "assisted")
        maximum = values.get("max_corrections", 3)
        raw_checks = values.get("checks", {})
        if (type(enabled) is not bool or mode not in ("assisted", "strict")
                or type(maximum) is not int or not 1 <= maximum <= 5
                or not isinstance(raw_checks, dict) or len(raw_checks) > _PAGE):
            raise TodoError("long_task.todo 配置无效：检查模式、纠偏次数（1–5）和验收项（最多 20 个）")
        checks = {}
        for key, check in raw_checks.items():
            if (not isinstance(key, str) or not _ID.fullmatch(key) or not isinstance(check, dict)
                    or set(check) - {"command", "working_dir", "shell_type", "artifact"}):
                raise TodoError("Todo 验收项必须有合法 ID 和明确的 Shell 验收配置")
            command, working_dir = check.get("command"), check.get("working_dir")
            shell_type, artifact = check.get("shell_type", "auto"), check.get("artifact", "")
            if (not isinstance(command, str) or not command.strip() or len(command) > 400
                    or not isinstance(working_dir, str) or not working_dir.strip() or len(working_dir) > 240
                    or not isinstance(shell_type, str) or len(shell_type) > 24
                    or not isinstance(artifact, str) or len(artifact) > 240):
                raise TodoError(f"Todo 验收项 {key} 必须提供 command 和 working_dir")
            path = PurePosixPath(artifact.replace("\\", "/"))
            if artifact and (path.is_absolute() or not path.parts or ".." in path.parts or ":" in artifact):
                raise TodoError(f"Todo 验收项 {key} 的产物必须是用户下载目录内的相对路径")
            checks[key] = Check(command.strip(), working_dir.strip(), shell_type, path.as_posix() if artifact else "")
        if enabled and mode == "strict" and not checks:
            raise TodoError("严格 Todo 必须在 long_task.todo.checks 中配置可信验收项")
        return cls(enabled, mode, maximum, checks)


def _counts(items):
    statuses = [item["status"] for item in items if item["status"] != _SUPERSEDED]
    completed = statuses.count("completed")
    return {"total": len(statuses), "completed": completed, "open": len(statuses) - completed}


def _public(board):
    return {key: board[key] for key in ("run_id", "goal", "goal_revision", "revision", "mode", "needs_review", "items")}


def session_todo(root, user, source, session_id, *, integration_id=""):
    """Read the current run (or one historical integration), without touching the store."""
    with card_read_connection(root, user) as db:
        if db is None:
            return None
        row = db.execute(
            "SELECT i.integration_id,i.status,i.response_closed,"
            "json_extract(i.record_json,'$.todo_board') AS board,"
            "json_extract(i.record_json,'$.todo_gate_reason') AS reason "
            "FROM card_integrations i JOIN card_sessions s USING(session_key) "
            "WHERE i.session_key=? AND s.generation=i.generation AND s.lifecycle!='deleted' "
            "AND json_extract(i.record_json,'$.withdrawn') IS NOT 1 "
            + ("AND i.integration_id=? " if integration_id else
               "AND (i.response_closed=0 OR EXISTS (SELECT 1 FROM context_cards c "
               "WHERE c.session_key=i.session_key AND c.event_key=i.integration_id||':initial')) ")
            + "ORDER BY i.response_closed,i.rowid DESC LIMIT 1",
            (session_key(source, session_id), integration_id) if integration_id else (session_key(source, session_id),),
        ).fetchone()
    if row is None or row["board"] is None:
        return None
    board = json.loads(row["board"])
    finished = bool(row["response_closed"])
    waiting = board.get("waiting_reason")
    return {**_public(board), "integration_id": row["integration_id"], "run_status": row["status"],
            "finished": finished, "waiting_for_guidance": not finished and bool(waiting),
            "end_reason": board.get("end_reason"),
            "gate_reason": row["reason"] if finished else waiting or (board["followup"] or {}).get("reason")}


class TodoStore:
    def __init__(self, integration: IntegrationStore, run_id: str, policy: TodoPolicy):
        self.integration = integration
        self.run_id = run_id
        self.policy = policy

    def _load(self, db):
        row = self.integration._row(db)
        record = json.loads(row["record_json"])
        board = record.get("todo_board")
        if board is None:
            board = {"run_id": self.run_id, "mode": self.policy.mode, "goal": "", "goal_revision": 1,
                     "revision": 0, "items": [], "needs_review": False, "evidence_after_seq": 0,
                     "corrections": 0, "followup": None}
        elif board["run_id"] != self.run_id or board["mode"] != self.policy.mode:
            raise TodoError("Todo 所属 Run 或模式已改变，不能继续旧清单")
        return row, record, board

    def _save(self, db, record, board):
        record["todo_board"] = board
        if db.execute("UPDATE card_integrations SET record_json=? WHERE integration_id=? AND response_closed=0",
                      (json_text(record), self.integration.id)).rowcount != 1:
            raise CardConflictError("整合已关闭，不能改写 Todo")

    def _proofs(self, db, board, *, through=None):
        """Find the latest real receipt for each configured check."""
        scope = self.integration.store
        root = user_dir(scope.user, scope.root) / "download"
        wanted = {}
        for key, check in self.policy.checks.items():
            if check.artifact:
                target = root / check.artifact
                try:
                    if (_contains_reparse_point(target, scope.root) or not target.is_file()
                            or not target.stat().st_size):
                        continue
                except FileNotFoundError:
                    continue
            wanted[key] = check
        if not wanted:
            return {}
        rows = db.execute(
            "SELECT t.original_call,t.execution_id,t.tool_call_id,t.status,c.seq,call.seq AS call_seq,"
            "json_type(c.raw_payload,'$.result.ok')='true' AND "
            "json_type(c.raw_payload,'$.result.result.exit_code')='integer' AND "
            "json_extract(c.raw_payload,'$.result.result.exit_code')=0 AS passed "
            "FROM card_tool_executions t "
            "JOIN context_cards c ON c.session_key=? AND c.integration_id=t.integration_id AND c.seq=t.last_result_seq "
            "JOIN context_cards call ON call.session_key=c.session_key AND call.event_key=t.execution_id||':call' "
            "WHERE t.integration_id=? AND t.status IN ('completed','failed','timed_out','cancelled') "
            "AND t.execution_live=0 AND call.seq>? "
            "AND json_extract(t.original_call,'$.name') IN ('shell','exec') "
            "AND NOT coalesce(json_extract(c.raw_payload,'$.result.result.cached'),0) "
            "AND NOT coalesce(json_extract(c.raw_payload,'$.result.result.duplicate'),0) "
            + ("AND c.seq<=? " if through is not None else "") + "ORDER BY c.seq DESC",
            (self.integration.key, self.integration.id, board["evidence_after_seq"])
            + ((through,) if through is not None else ()),
        )
        proofs = {}
        for receipt in rows:
            original_call = json.loads(receipt["original_call"])
            arguments = original_call["arguments"]
            tool_name = str(original_call.get("name") or "shell")
            for key in list(wanted):
                if wanted[key].matches(arguments):
                    if receipt["status"] == "completed" and receipt["passed"]:
                        proofs[key] = (receipt["call_seq"], {
                            "check": key, "call_id": receipt["tool_call_id"],
                            "execution_id": receipt["execution_id"], "seq": receipt["seq"],
                            "tool": tool_name, "exit_code": 0,
                        })
                    del wanted[key]
            if not wanted:
                break
        return proofs

    @contextmanager
    def _write(self, request: TodoRequest | None, cancel_event):
        # Take the database writer first. Release the offer guard only after commit/rollback.
        with ExitStack() as guards, self.integration.store.db(write=True) as db:
            row, record, board = self._load(db)
            revision = board["revision"]
            empty = not board["items"] and not board.get("end_reason")
            try:
                if cancel_event.is_set() or row["response_closed"]:
                    raise TodoError("Run 已取消或结束，不能改写 Todo", code="todo_closed", suggested_action="stop")
                if request is not None:
                    if request.store is not self or request.last_seq != row["acknowledged_seq"]:
                        raise TodoError("Todo 请求快照已失效，请根据最新上下文重新判断",
                                        code="todo_stale_request", suggested_action="review_context")
                    if (not guards.enter_context(request.guard_delivery())
                            or board["evidence_after_seq"] > request.last_seq
                            or db.execute(
                                "SELECT 1 FROM context_cards WHERE session_key=? AND integration_id=? AND seq>? "
                                "AND raw_kind='user_text' AND raw_level='guidance' LIMIT 1",
                                (self.integration.key, self.integration.id, request.last_seq),
                            ).fetchone()):
                        raise TodoError("用户已补充引导，本次未写入。请先核对新要求，再决定如何调整清单",
                                        code="todo_guidance_changed", suggested_action="review_guidance")
                yield db, record, board, row["acknowledged_seq"]
                if cancel_event.is_set():
                    raise TodoError("Run 已取消，不能改写 Todo", code="todo_closed", suggested_action="stop")
            except TodoError as error:
                # Report the pre-transaction state, not a mutation being rolled back.
                error.state.update(current_revision=revision, can_create=empty and error.code not in {
                    "todo_closed", "todo_stale_request", "todo_guidance_changed",
                })
                raise

    def apply(self, action, *, cancel_event, expected_revision=None, goal=None, changes=None, offset=0, reason=None,
              request: TodoRequest | None = None):
        if action == "get":
            with self.integration.store.db() as db:
                _, _, board = self._load(db)
                counts = _counts(board["items"])
                return {
                    "ok": True,
                    "revision": board["revision"],
                    **counts,
                    "can_create": not board["items"] and not board.get("end_reason"),
                    "needs_review": bool(board.get("needs_review")),
                    "board": {
                        **_public(board), **counts,
                        "items": board["items"][offset:offset + _PAGE],
                    },
                }
        if action not in {"create", "apply", "end"}:
            raise TodoError("Todo 操作必须是 create、apply、get 或 end")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise TodoError("expected_revision 只能是非负整数，通常应省略")
        if request is None and expected_revision is None:
            raise TodoError("缺少宿主绑定的 Todo 请求快照，不能写入", code="todo_snapshot_missing",
                            suggested_action="review_context")
        with self._write(request, cancel_event) as (db, record, board, acknowledged_seq):
            revision = board["revision"]
            mounted = bool(board["items"])
            if board.get("end_reason"):
                raise TodoError("Todo 已申请提前结束，等待 Run 收尾", code="todo_ending", suggested_action="stop")
            pure_add = bool(goal and goal.strip() and changes and all(c["op"] == "add" for c in changes))
            legacy_create = action == "apply" and pure_add and (
                expected_revision == 0 or (request is not None and request.can_create)
            )
            if mounted and (action == "create" or legacy_create):
                raise TodoError(f"当前 Run 已挂载 Todo 清单，不能重复创建；当前 revision={revision}。"
                                "请根据动态尾部 run_todo 继续维护原清单",
                                code="todo_already_exists", suggested_action="apply")
            creating = not mounted and action in {"create", "apply"}
            if creating and not pure_add:
                raise TodoError("首次创建 Todo 需要非空 goal 和至少一个 add 步骤",
                                code="todo_invalid_create", suggested_action="create")
            # A legacy version hint is correctable only for a pure create on a still-empty,
            # unchanged request. Never promote the live revision to the caller's expectation.
            mismatch = expected_revision is not None and expected_revision != revision
            stale = request is not None and (request.revision != revision or request.can_create == mounted)
            if stale or (mismatch and not (request is not None and creating)):
                raise TodoError(f"Todo 版本冲突；当前 revision={revision}。"
                                "请核对最新动态尾部 run_todo 后再提交，勿直接重放旧请求",
                                code="todo_revision_conflict", suggested_action="review_context")
            if action == "end":
                if not board["items"] or not (reason and reason.strip()):
                    raise TodoError("end 需要已建立的 Todo 和非空的结束理由")
                counts = _counts(board["items"])
                if counts["total"] and not counts["open"]:
                    raise TodoError(
                        "所有当前步骤均已完成，不能用 end 收尾。若目标待复核，请先用 todo apply 确认原 goal 或提交新 goal；"
                        "满足收尾条件后直接回复正文。若还有实际未完成的工作，先更新清单。"
                    )
                board.update(end_reason=reason.strip(), followup=None, waiting_reason=None,
                             revision=board["revision"] + 1)
                self._save(db, record, board)
                return {"ok": True, "revision": board["revision"], "end_reason": board["end_reason"],
                        **counts, "can_create": False,
                        "needs_review": bool(board.get("needs_review"))}
            if not changes and goal is None:
                raise TodoError("apply 需要目标或变更")
            items = {item["id"]: item for item in board["items"]}
            changes = changes or []
            if len({change["id"] for change in changes}) != len(changes):
                raise TodoError("同一个 Todo 在一次 apply 中只允许一项变更")
            if sum(change["op"] == "request_complete" for change in changes) > 3:
                raise TodoError("一次最多申请完成三项")
            review = board["needs_review"]
            goal_updated = False
            if goal is not None:
                goal = goal.strip()
                if not goal:
                    raise TodoError("Todo 目标不能为空")
                goal_updated = goal != board["goal"] or review
                board.update(goal=goal, needs_review=False)
            has_replacement = any(change["op"] in {"add", "update"} for change in changes)
            strict = board["mode"] == "strict"
            completed_ids = set(board.get("completed_ids", ()))
            completed_ids.update(item["id"] for item in items.values()
                                 if item["status"] == "completed" and item["goal_revision"] == board["goal_revision"])
            completions = []
            reopen_after = None
            for change in changes:
                key, op = change["id"], change["op"]
                item = items.get(key)
                if op == "add":
                    if item is not None or not change.get("title", "").strip():
                        raise TodoError(f"必须为新 Todo {key} 提供唯一 ID 和非空标题")
                    items[key] = {"id": key, "title": change["title"].strip(), "required": change.get("required", True),
                                  "status": "pending", "reason": "", "verification": "unverified",
                                  "evidence": [], "goal_revision": board["goal_revision"]}
                    continue
                if item is None or item["status"] == _SUPERSEDED:
                    raise TodoError(f"Todo {key} 不存在或已被替代")
                if op == "request_complete":
                    completions.append(change)
                    continue
                if strict and item["status"] == "completed":
                    if reopen_after is None:
                        reopen_after = db.execute("SELECT last_seq FROM card_sessions WHERE session_key=?",
                                                  (self.integration.key,)).fetchone()[0]
                    item["evidence_after_seq"] = reopen_after
                if op == "update":
                    status = change.get("status", "pending")
                    if status not in ("pending", "in_progress"):
                        raise TodoError("update 的 status 只允许 pending 或 in_progress。"
                                        "申请完成请用 op=request_complete，并省略 status。")
                    title = change.get("title", item["title"]).strip()
                    if not title:
                        raise TodoError("Todo 标题不能为空")
                    item.update(title=title, status=status, reason="",
                                verification="unverified", evidence=[])
                elif op in _REASONED_CHANGES:
                    reason = change.get("reason", "").strip()
                    if not reason:
                        raise TodoError(f"Todo {key} 的 {op} 操作需要说明原因")
                    if op == "supersede" and not (has_replacement or (
                        review and goal is not None and item["goal_revision"] < board["goal_revision"]
                    )):
                        raise TodoError("替换步骤时，请在同一次 apply 中新增或更新接替的步骤；"
                                        "若用户改变了目标，可在复核目标时标记被替代的旧步骤")
                    item.update(status=_REASONED_CHANGES[op], reason=reason, verification="unverified", evidence=[])
                else:
                    raise TodoError(f"Todo {key} 的操作无效：{op}")
            if len(items) > _MAX_ITEMS:
                raise TodoError("Todo 最多 100 项")

            proofs = self._proofs(db, board, through=acknowledged_seq) if strict and completions else {}
            results, rejected = [], {}
            for change in completions:
                key = change["id"]
                item = items[key]
                keys = change.get("check_ids", [])
                if strict and (not keys or any(
                    check not in proofs or proofs[check][0] <= item.get("evidence_after_seq", 0) for check in keys
                )):
                    error = {"code": "todo_evidence_missing",
                             "message": f"Todo {key} 没有本轮已确认的可信验收回执；重开的事项需要新的回执"}
                    rejected[key] = error
                    results.append({"id": key, "status": "rejected", "error": error})
                    continue
                if key not in completed_ids:
                    board["corrections"] = 0
                    completed_ids.add(key)
                verification = "passed" if strict else "unverified"
                item.update(status="completed", reason="", verification=verification,
                            evidence=[proofs[check][1] for check in dict.fromkeys(keys)] if strict else [],
                            goal_revision=board["goal_revision"])
                results.append({"id": key, "status": "completed", "verification": verification})
            board["items"] = list(items.values())
            if strict and sum(item["status"] == "in_progress" for item in items.values()) > 1:
                raise TodoError("严格模式最多同时进行一项")
            applied = [items[change["id"]] for change in changes if change["id"] not in rejected]
            outcome = {**_counts(board["items"]), "items": applied, "results": results, "rejected_count": len(rejected)}
            if applied or goal_updated:
                board["completed_ids"] = sorted(completed_ids)
                board["revision"] += 1
                self._save(db, record, board)
            elif rejected:
                return {"ok": False, "revision": board["revision"], **outcome,
                        "can_create": False, "needs_review": bool(board.get("needs_review")),
                        "error": {**next(iter(rejected.values())), "category": "todo_precondition",
                                  "current_revision": revision, "can_create": False, "suggested_action": "verify"}}
            return {"ok": True, "revision": board["revision"], **outcome,
                    "can_create": False, "needs_review": bool(board.get("needs_review")),
                    **({"revision_adjusted": True} if mismatch else {})}

    def steer(self, seq, *, transaction):
        _, record, board = self._load(transaction)
        # An empty assisted Run stays boardless. _write fences its RAW guidance independently.
        if (board["revision"] == 0 and board["mode"] != "strict") or seq <= board["evidence_after_seq"]:
            return
        board.update(goal_revision=board["goal_revision"] + 1, revision=board["revision"] + 1,
                     corrections=0, completed_ids=[], followup=None, waiting_reason=None, end_reason=None,
                     needs_review=bool(board["goal"]), evidence_after_seq=seq)
        # Keep prior work visible; strict proof from before the steer is no longer current.
        if board["mode"] == "strict":
            for item in board["items"]:
                if item["status"] == "completed":
                    item.update(status="pending", verification="unverified", evidence=[])
        self._save(transaction, record, board)

    def engaged(self):
        with self.integration.store.db() as db:
            _, _, board = self._load(db)
            return bool(board["items"]) or board["mode"] == "strict"

    def can_repeat_check(self, arguments):
        """Allow an explicit recheck after reopening, without replaying other Shell calls."""
        if self.policy.mode != "strict":
            return False
        checks = [check for check in self.policy.checks.values() if check.matches(arguments)]
        if not checks:
            return False
        with self.integration.store.db() as db:
            _, _, board = self._load(db)
            open_items = [item for item in board["items"] if item["status"] not in {"completed", _SUPERSEDED}]
            if not open_items or board["needs_review"] or board.get("end_reason"):
                return False
            after = max(board["evidence_after_seq"], *(item.get("evidence_after_seq", 0) for item in open_items))
            if not after:
                return False
            # One repeat per new evidence boundary. A rejected duplicate is not a real attempt.
            calls = db.execute(
                "SELECT t.original_call FROM card_tool_executions t JOIN context_cards c "
                "ON c.session_key=? AND c.event_key=t.execution_id||':call' "
                "WHERE t.integration_id=? AND c.seq>? AND json_extract(t.original_call,'$.name') IN ('shell','exec') "
                "AND (t.execution_live=1 OR t.status IN ('completed','failed','timed_out','cancelled'))",
                (self.integration.key, self.integration.id, after),
            )
            return not any(check.matches(json.loads(call[0])["arguments"]) for call in calls for check in checks)

    def end_request(self):
        with self.integration.store.db() as db:
            _, _, board = self._load(db)
            reason = board.get("end_reason")
            return (board["revision"], reason) if reason else None

    def gate(self):
        """Pure exit decision over the durable board and execution facts."""
        with self.integration.store.db() as db:
            row, _, board = self._load(db)
            strict = board["mode"] == "strict"
            proofs = self._proofs(db, board, through=row["acknowledged_seq"]) if strict else {}
            reason = self._gate_reason(board, proofs)
            proof_seq = max((proof["seq"] for _, proof in proofs.values()), default=0)
            return board["revision"], reason, proof_seq

    def _gate_reason(self, board, proofs):
        active = [item for item in board["items"] if item["status"] != _SUPERSEDED]
        reason = ""
        if board["needs_review"]:
            reason = "todo_goal_review"
        elif (board["items"] and not active) or any(item["status"] != "completed" for item in active):
            reason = "todo_incomplete"
        elif board["mode"] == "strict":
            covered = set()
            for item in active:
                evidence = item["evidence"]
                if (item["verification"] != "passed" or not evidence
                        or any(entry["check"] not in proofs
                               or proofs[entry["check"]][0] <= item.get("evidence_after_seq", 0)
                               or proofs[entry["check"]][1]["seq"] < entry["seq"]
                               for entry in evidence)):
                    reason = "todo_verification_failed"
                    break
                covered.update(entry["check"] for entry in evidence)
            if not active or covered != self.policy.checks.keys():
                reason = "todo_verification_failed"
        return reason

    def correct(self, revision, reason, *, proof_seq=0):
        """Spend one correction; a newly acknowledged check resets the streak."""
        with self.integration.store.db(write=True) as db:
            _, record, board = self._load(db)
            if board["revision"] != revision:
                raise CardConflictError("Todo 在终态判定期间发生变化")
            prior_proof = board.get("correction_proof_seq", 0)
            corrections = 0 if proof_seq > prior_proof else board["corrections"]
            if corrections >= self.policy.max_corrections:
                return False
            board.update(corrections=corrections + 1, correction_proof_seq=max(proof_seq, prior_proof),
                         followup={"id": "todo_" + uuid4().hex, "reason": reason}, waiting_reason=None)
            self._save(db, record, board)
            return True

    def acknowledge(self, identity):
        with self.integration.store.db(write=True) as db:
            _, record, board = self._load(db)
            if (board["followup"] or {}).get("id") == identity:
                board["followup"] = None
                self._save(db, record, board)

    def tail(self, input_limit):
        with self.integration.store.db() as db:
            row, _, board = self._load(db)
            proofs = self._proofs(db, board) if board["mode"] == "strict" else {}
            if row["response_closed"] or board.get("end_reason"):
                state = "ending"
            elif not board["items"]:
                state = "not_created"
            elif board["needs_review"]:
                state = "needs_review"
            elif self._gate_reason(board, {k: v for k, v in proofs.items() if v[1]["seq"] <= row["acknowledged_seq"]}):
                state = "active"
            else:
                state = "ready_to_finish"
            data = {"state": state, "can_create": state == "not_created",
                    "mode": board["mode"], "goal_revision": board["goal_revision"], "revision": board["revision"],
                    **_counts(board["items"]), "needs_review": board["needs_review"], "items": []}
            if board["needs_review"]:
                data["review_hint"] = (
                    "核对用户最新引导。只补充执行方式时，用 todo apply 原样提交 goal，确认目标不变；"
                    "确实改变目标时，提交新 goal 并调整步骤。可在同一次 apply 中更新步骤。"
                )
            if board["followup"]:
                notes = {
                    "todo_goal_review": "目标尚未复核。按 review_hint 确认目标后再收尾，不要用 end 代替复核。",
                    "todo_incomplete": "继续处理未完成步骤；已做完的步骤用 todo apply 的 request_complete 申请完成。"
                                       "受阻、跳过或取消都不算完成。",
                    "todo_verification_failed": "补足或更新验收证据；不要重放已确认的副作用。",
                }
                data["followup"] = {
                    **board["followup"],
                    "message": notes[board["followup"]["reason"]]
                    + "全部步骤完成且通过适用的验收后，直接回复正文。todo end 只用于确需提前停止。",
                }
            if board["mode"] == "strict":
                data["checks_passed"] = list(proofs)
                data["checks_need_refresh"] = sorted({
                    key for key, (call_seq, _) in proofs.items()
                    if any(item["status"] not in {"completed", _SUPERSEDED}
                           and call_seq <= item.get("evidence_after_seq", 0) for item in board["items"])
                })
                data["checks"] = {key: check.arguments() for key, check in self.policy.checks.items()}
        budget = min(2000, max(160, input_limit // 20)) + estimate_tokens(json_text(data.get("checks", {})))
        data["goal"] = board["goal"] if board["needs_review"] else board["goal"][:120]
        priority = {"blocked": 0, "in_progress": 1, "pending": 2, "cancelled": 3, "skipped": 3}
        items = sorted((item for item in board["items"] if item["status"] != _SUPERSEDED),
                       key=lambda item: priority.get(item["status"], 4))
        for item in items[:_PAGE]:
            data["items"].append({"id": item["id"], "status": item["status"], "title": item["title"][:80],
                                  **({"reason": item["reason"][:80]} if item["reason"] else {})})
            if estimate_tokens(json_text(data)) > budget:
                data["items"].pop()
                break
        return data
