"""Numeric request receipts. No messages, arguments or provider payloads are retained."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3

from run.cards.models import json_text
from run.config import user_dir
from run.infra import SchemaMigrationError, enable_wal, execute_schema, schema_migration, schema_needs_repair

BEIJING = timezone(timedelta(hours=8))
BACKGROUND_SCHEMA_VERSION = 2
COUNTERS = ("sent_tokens", "received_tokens", "total_tokens", "cached_tokens", "cache_base",
            "request_count", "tool_count", "estimated_count", "unknown_count", "reasoning_tokens")
FIELDS = ("event_id", "occurred_at", "kind", "session_key", "generation", "integration_id",
          "task_id", "parent_id", "agent", "purpose", "model", "tool", "call_key", "state")
ATTRIBUTION_FIELDS = ("root_execution_id", "execution_id")
EVENT_COLUMNS = FIELDS + COUNTERS + ATTRIBUTION_FIELDS
REQUIRED = {"usage_events": EVENT_COLUMNS, "usage_totals": ("axis", "bucket") + COUNTERS}
_NUMBERS = ",".join(f"{k} INTEGER NOT NULL CHECK(typeof({k})='integer' AND {k}>=0)" for k in COUNTERS)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS usage_events(
    event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, kind TEXT NOT NULL,
    session_key TEXT NOT NULL, generation TEXT NOT NULL, integration_id TEXT NOT NULL,
    task_id TEXT NOT NULL, parent_id TEXT NOT NULL, agent TEXT NOT NULL,
    purpose TEXT NOT NULL, model TEXT NOT NULL, tool TEXT NOT NULL, call_key TEXT NOT NULL,
    state TEXT NOT NULL, {_NUMBERS},
    root_execution_id TEXT NOT NULL DEFAULT '',
    execution_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_usage_session ON usage_events(session_key,integration_id,occurred_at);
CREATE INDEX IF NOT EXISTS idx_usage_root ON usage_events(root_execution_id,occurred_at);
CREATE INDEX IF NOT EXISTS idx_usage_execution ON usage_events(execution_id);
CREATE TABLE IF NOT EXISTS usage_totals(
    axis TEXT NOT NULL, bucket TEXT NOT NULL, {_NUMBERS}, PRIMARY KEY(axis,bucket)
);
"""
# This is part of the same transaction as a purge, including bulk purge. The
# anonymous request fingerprint survives replays; a new generation cannot inherit it.
PURGE = """
CREATE TRIGGER IF NOT EXISTS usage_detach AFTER UPDATE OF lifecycle,generation ON card_sessions
WHEN NEW.lifecycle='deleted' OR OLD.generation!=NEW.generation
BEGIN
    UPDATE usage_events SET session_key='',generation='',integration_id='',task_id='',parent_id='',
        call_key='',root_execution_id='',execution_id='' WHERE session_key=OLD.session_key;
    DELETE FROM usage_totals WHERE axis='session' AND bucket=OLD.session_key;
END;
"""
# Install with the first history roll-up, including on already initialized v11
# databases. These counters belong to history, never to a reporting window.
_HISTORY_PURGE = """
CREATE TRIGGER IF NOT EXISTS usage_history_detach AFTER UPDATE OF lifecycle,generation ON card_sessions
WHEN NEW.lifecycle='deleted' OR OLD.generation!=NEW.generation
BEGIN
    DELETE FROM usage_totals WHERE axis IN ('direct:'||OLD.session_key,'extra:'||OLD.session_key);
END
"""
_INSERT = (
    "INSERT INTO usage_events(" + ",".join(EVENT_COLUMNS) + ") VALUES("
    + ",".join("?" for _ in EVENT_COLUMNS) + ")"
)
_SET = ",".join(f"{k}=?" for k in COUNTERS)
_ADD = ",".join(f"{k}={k}+?" for k in COUNTERS)
_TOTAL = "INSERT INTO usage_totals VALUES(" + ",".join("?" for _ in REQUIRED["usage_totals"]) + ")"
SUMS = ",".join(f"sum({k}) AS {k}" for k in COUNTERS)


def identity(*parts):
    return hashlib.sha256(json_text(parts).encode()).hexdigest()


def stamp(when=None):
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    when = when or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(BEIJING).isoformat(timespec="microseconds")


def number(value):
    try:
        return min(2**62 - 1, max(0, int(value or 0)))
    except (ValueError, TypeError, OverflowError):
        return 0


def _cached(data):
    for key in ("cached_input_tokens", "cached_prompt_tokens", "cache_hit_tokens", "cached_tokens",
                "cache_read_input_tokens", "prompt_cache_hit_tokens"):
        if data.get(key) is not None:
            return number(data[key])
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = data.get(key)
        if isinstance(details, dict) and details.get("cached_tokens") is not None:
            return number(details["cached_tokens"])
    return None


def cache_tokens(data):
    direct = _cached(data)
    if direct is not None:
        return direct
    raw = data.get("provider_raw")
    entries = raw if isinstance(raw, list) else [raw]
    hits = [_cached(item) for item in entries if isinstance(item, dict)]
    known = [value for value in hits if value is not None]
    return sum(known) if known else None


def counts(data, *, legacy=False):
    sent = number(data.get("input_tokens") if data.get("input_tokens") is not None else data.get("prompt_tokens"))
    received = number(data.get("output_tokens") if data.get("output_tokens") is not None else data.get("completion_tokens"))
    total = number(data.get("total_tokens")) if data.get("total_tokens") is not None else sent + received
    hit = cache_tokens(data)
    missed = data.get("cache_miss_tokens")
    base = 0 if hit is None else (sent if missed is None else hit + number(missed))
    measurement = data["measurement"] if isinstance(data.get("measurement"), dict) else {}
    estimated = legacy or data.get("estimated") or measurement.get("mode") in ("estimated", "mixed")
    known = any(data.get(k) is not None for k in
                ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"))
    requests = number(data.get("provider_request_count")) if legacy else 1
    return (sent, received, total, min(hit or 0, base), base, requests, 0,
            int(bool(estimated)), int(not known and not legacy), number(data.get("reasoning_tokens")))


def upgrade_usage_schema(db: sqlite3.Connection) -> None:
    """Additive upgrade for usage_events columns and indexes."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(usage_events)")}
    if columns:
        for column in ATTRIBUTION_FIELDS:
            if column not in columns:
                db.execute(f"ALTER TABLE usage_events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    execute_schema(db, SCHEMA)


def events_select_sql(db: sqlite3.Connection, alias: str = "main") -> tuple[str, bool]:
    """Return an explicit SELECT over usage_events compatible with pre-v12/v1 read-only DBs."""
    columns = {row[1] for row in db.execute(f"PRAGMA {alias}.table_info(usage_events)")}
    complete = all(column in columns for column in EVENT_COLUMNS)
    projection = ",".join(
        column if column in columns else f"'' AS {column}"
        for column in EVENT_COLUMNS
    )
    return f"SELECT {projection} FROM {alias}.usage_events", complete


@dataclass(frozen=True)
class Scope:
    key: str = ""
    generation: str = ""
    turn: str = ""
    task: str = ""
    parent: str = ""
    agent: str = ""
    purpose: str = "conversation"
    tool: str = ""
    call: str = ""
    run_count: int = 0
    root: str = ""
    execution_id: str = ""

    def for_tool(self, name, call_id, *, execution_id: str | None = None):
        return replace(
            self,
            tool=name,
            purpose="tool",
            call=identity("call", self.key, self.generation, self.turn, self.task, self.run_count, call_id),
            execution_id=self.execution_id if execution_id is None else execution_id,
        )


@dataclass(frozen=True)
class ReceiptSnapshot:
    state: str
    values: tuple[int, ...]
    owner: str


def _delta(db, axis, bucket, values):
    if not db.execute(f"UPDATE usage_totals SET {_ADD} WHERE axis=? AND bucket=?",
                      (*values, axis, bucket)).rowcount:
        db.execute(_TOTAL, (axis, bucket, *values))


def record(db, scope, event_id, kind, values, *, model="", state="final", at=None,
           verified=False, previous: ReceiptSnapshot | None = None):
    """Snapshot replacement and both projections share the caller's write lock."""
    old = db.execute("SELECT * FROM usage_events WHERE event_id=?", (event_id,)).fetchone()
    if old:
        previous = ReceiptSnapshot(old["state"], tuple(old[k] for k in COUNTERS), old["session_key"])
    if previous:
        if previous.state == "final" or (previous.state == "partial" and state == "unknown"):
            return
        delta = tuple(value - before for value, before in zip(values, previous.values))
        if not any(delta) and previous.state == state:
            return
        if not old:
            # Retention crossed a live stream. Correct only the existing history
            # bucket; never recreate expired logs or a purged session.
            axis = ("extra:" if scope.agent or scope.tool else "direct:") + scope.key
            if scope.key and scope.turn and previous.owner == scope.key and db.execute(
                f"UPDATE usage_totals SET {_ADD} WHERE axis=? AND bucket=?",
                (*delta, axis, scope.turn),
            ).rowcount:
                return scope.key
            return ""
        when, key = old["occurred_at"], old["session_key"]
        db.execute(f"UPDATE usage_events SET state=?,{_SET} WHERE event_id=?", (state, *values, event_id))
    else:
        if scope.key and not verified and not db.execute(
            "SELECT 1 FROM card_sessions s WHERE session_key=? AND generation=? AND lifecycle!='deleted' "
            "AND (?='' OR EXISTS (SELECT 1 FROM card_integrations i WHERE i.integration_id=? "
            "AND i.session_key=s.session_key AND i.generation=s.generation))",
            (scope.key, scope.generation, scope.turn, scope.turn),
        ).fetchone():
            scope = Scope(purpose=scope.purpose, agent=scope.agent, tool=scope.tool)
        key, when, delta = scope.key, stamp(at), values
        db.execute(_INSERT, (event_id, when, kind, key, scope.generation, scope.turn, scope.task,
                             scope.parent, scope.agent, scope.purpose, model, scope.tool, scope.call,
                             state, *values, scope.root, scope.execution_id))
    if any(delta):
        _delta(db, "hour", when[:13], delta)
        if key:
            _delta(db, "session", key, delta)
    return key


def record_tool(db, scope, name, call_id, *, at=None, verified=False, execution_id: str | None = None):
    tool = scope.for_tool(name, call_id, execution_id=execution_id)
    record(db, tool, tool.call, "tool", (0, 0, 0, 0, 0, 0, 1, 0, 0, 0), at=at, verified=verified)


def legacy_turn(db, scope, usage, at, *, closed=True):
    if not isinstance(usage, dict) or not usage:
        return
    record(db, replace(scope, purpose="legacy"), identity("legacy", scope.key, scope.generation, scope.turn),
           "legacy", counts(usage, legacy=True), at=at, state="final" if closed else "partial", verified=True)


# Older registrars timestamped synthetic outcomes as well. Cancelled and failed
# executions can have been launched; do not infer otherwise from the result.
SYNTHETIC_STATUSES = (
    "blocked", "duplicate_blocked", "duplicate_reused", "identical_call_blocked",
    "invalid_arguments", "retry_reuse_blocked", "temporarily_unavailable", "not_executed",
)
TOOL_STARTED = "t.started_at!='' AND t.status NOT IN (" + ",".join("?" for _ in SYNTHETIC_STATUSES) + ")"


def backfill(source, dest):
    """One baseline per historical integration; never reconstruct requests from RAW tokens."""
    for row in source.execute(
        "SELECT i.session_key,i.generation,i.integration_id,i.updated_at,i.response_closed,"
        "json_extract(m.value_json,'$.usage') AS usage FROM card_integrations i "
        "JOIN card_integration_metadata m USING(integration_id) JOIN card_sessions s USING(session_key) "
        "WHERE s.lifecycle!='deleted' AND i.generation=s.generation ORDER BY i.rowid"
    ):
        legacy_turn(dest, Scope(*row[:3]), json.loads(row[5]) if isinstance(row[5], str) else None,
                    row[3], closed=bool(row[4]))
    for row in source.execute(
        "SELECT i.session_key,i.generation,i.integration_id,json_extract(t.original_call,'$.name'),"
        "t.tool_call_id,t.started_at,t.execution_id FROM card_tool_executions t JOIN card_integrations i USING(integration_id) "
        "JOIN card_sessions s USING(session_key) WHERE s.lifecycle!='deleted' AND i.generation=s.generation "
        f"AND {TOOL_STARTED} ORDER BY t.rowid", SYNTHETIC_STATUSES
    ):
        record_tool(dest, Scope(*row[:3]), row[3] or "unknown", row[4], at=row[5], verified=True,
                    execution_id=row[6])


@contextmanager
def projections(db):
    """Old read-only archives use the exact same projection without migrating the source."""
    if db is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 11:
        yield db
        return
    # A temporary database can spill old archive projections to disk instead
    # of pinning every historical tool receipt in RAM. No files for a new user.
    with closing(sqlite3.connect("" if db is not None else ":memory:", uri=True)) as projection:
        projection.row_factory = sqlite3.Row
        execute_schema(projection, SCHEMA)
        if db is not None:
            backfill(db, projection)
        yield projection


def session_usage(row):
    from run.infra import new_usage_total
    data = new_usage_total()
    if row is None:
        return data
    data.update(prompt_tokens=row["sent_tokens"], input_tokens=row["sent_tokens"],
                completion_tokens=row["received_tokens"], output_tokens=row["received_tokens"],
                total_tokens=row["total_tokens"], provider_request_count=row["request_count"],
                reasoning_tokens=row["reasoning_tokens"], estimated=bool(row["estimated_count"]),
                tool_count=row["tool_count"], unknown_count=row["unknown_count"])
    if row["cache_base"]:
        hits = row["cached_tokens"]
        data.update(cached_prompt_tokens=hits, cached_input_tokens=hits,
                    cache_miss_tokens=row["cache_base"] - hits, cache_hit_rate=round(hits / row["cache_base"], 6))
    return data


EXTRA_REQUEST = "kind='request' AND (agent!='' OR tool!='')"


def turn_totals(db, key, turns):
    """Bound reads to visible turns. Do not replace rich provider metadata with a narrower schema."""
    if not turns or db.execute("PRAGMA user_version").fetchone()[0] < 11:
        return {}
    # A visible plan can include runs from earlier pages. Keep both indexed
    # probes below the SQLite variable limit, even for very long plans.
    ids, result = list(turns), {}
    columns = ",".join(COUNTERS)
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        args = ",".join("?" for _ in batch)
        rows = db.execute(
            f"SELECT integration_id,extra,{SUMS} FROM ("
            f"SELECT integration_id,({EXTRA_REQUEST}) AS extra,{columns} FROM usage_events "
            f"WHERE session_key=? AND integration_id IN ({args}) UNION ALL "
            f"SELECT bucket,axis=?,{columns} FROM usage_totals WHERE axis IN (?,?) AND bucket IN ({args})"
            ") GROUP BY integration_id,extra",
            (key, *batch, "extra:" + key, "direct:" + key, "extra:" + key, *batch))
        for row in rows:
            result.setdefault(row["integration_id"], {})[bool(row["extra"])] = {
                k: row[k] for k in COUNTERS}
    return result


def inclusive(direct, summary, *, live=False):
    """Only compare like-for-like receipts. A child cannot replace a missing main request."""
    if not summary and not live:
        return direct
    summary = summary or {}
    main, extra = summary.get(False, {}), summary.get(True, {})
    saved = number(direct.get("provider_request_count"))
    observed = main.get("request_count", 0)
    delegated = extra.get("request_count", 0)
    # At close the runtime knows *direct* usage. At read time a saved rollup
    # may already contain children. Persist a numeric fallback only on gaps.
    fallback: dict[str, int] | None = direct.get("direct_fallback")
    if not isinstance(fallback, dict) or not all(isinstance(fallback.get(k), int) for k in COUNTERS):
        fallback = None
    missing = live and (observed < saved or (
        observed == saved and main.get("unknown_count") and not direct.get("unknown_count")
        and number(direct.get("total_tokens")) > main.get("total_tokens", 0)
    ))
    if missing:
        fallback = dict(zip(COUNTERS, counts(direct)))
        fallback.update(request_count=saved, tool_count=main.get("tool_count", 0))
    if fallback and (observed < fallback["request_count"] or (
            observed == fallback["request_count"] and main.get("unknown_count"))):
        main = {**fallback, "tool_count": main.get("tool_count", fallback["tool_count"])}
        fallback = main
    elif not live and (observed + delegated < saved or
                       (not observed and saved and not direct.get("included_extra"))):
        # Ambiguous pre-upgrade rollup: never exchange a known main snapshot
        # for only a child with an identical request count.
        return direct
    if not main and not extra:
        return direct
    merged = {k: main.get(k, 0) + extra.get(k, 0) for k in COUNTERS}
    if not merged["request_count"]:
        return direct
    result = dict(direct)
    if fallback and main is not fallback:
        result.pop("accounting_incomplete", None)
    for key in ("direct_fallback", "included_extra", "cached_prompt_tokens", "cached_input_tokens",
                "cache_miss_tokens", "cache_hit_rate"):
        result.pop(key, None)
    result.update({k: v for k, v in session_usage(merged).items() if k not in ("media", "stages", "measurement")})
    if delegated:
        result["included_extra"] = delegated
    if fallback and main is fallback:
        result["direct_fallback"] = fallback
        result["accounting_incomplete"] = True
    return result


def background_path(root, user):
    from plugins._creator_security import reject_link_components
    path = user_dir(user, root) / "runtime" / "token_usage.sqlite3"
    for part in (path, path.with_suffix(".sqlite3-wal"), path.with_suffix(".sqlite3-shm"),
                 path.with_suffix(".sqlite3-journal")):
        reject_link_components(root, part, label="Token 日志")
        if part.exists() and (not part.is_file() or part.stat().st_nlink != 1):
            raise ValueError("Token 日志必须是普通文件")
    return path


@contextmanager
def usage_writer(root, user, *, background):
    # An independent job cannot create or migrate its user's conversation history.
    if not background:
        from run.cards.schema import connection
        with connection(root, user, write=True) as db:
            yield db
        return
    path = background_path(root, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] != BACKGROUND_SCHEMA_VERSION:
            with schema_migration(db, target=BACKGROUND_SCHEMA_VERSION, meta_table=None, required=REQUIRED):
                upgrade_usage_schema(db)
        elif schema_needs_repair(db, REQUIRED):
            raise SchemaMigrationError("独立 Token 日志结构不完整")
        if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            enable_wal(db)
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def attach_background(db, root, user):
    path = background_path(root, user)
    if not path.is_file():
        return False
    db.execute("ATTACH DATABASE ? AS jobs", (path.resolve().as_uri() + "?mode=ro",))
    version = db.execute("PRAGMA jobs.user_version").fetchone()[0]
    if version == 0 and not db.execute("SELECT 1 FROM jobs.sqlite_schema LIMIT 1").fetchone():
        return False  # Another connection is creating the first receipt.
    if version not in (1, BACKGROUND_SCHEMA_VERSION):
        raise SchemaMigrationError("独立 Token 日志版本不受支持")
    return True


def expire(root, user, *, days, now):
    """Bound lock time and memory even after a long offline interval."""
    from run.cards.schema import read_connection
    if type(days) is not int or not 0 <= days <= 3650:
        raise ValueError("Token 日志保留期限无效")
    if not days:
        return 0
    cutoff = (now.astimezone(BEIJING).date() - timedelta(days=days - 1)).isoformat()
    partitions = []
    with read_connection(root, user) as db:
        if db is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 11 and db.execute(
            "SELECT 1 FROM usage_events WHERE occurred_at<? LIMIT 1", (cutoff,)
        ).fetchone():
            partitions.append(False)
    path = background_path(root, user)
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM usage_events WHERE occurred_at<? LIMIT 1", (cutoff,)).fetchone():
                partitions.append(True)
    deleted = 0
    for background in partitions:
        while True:
            with usage_writer(root, user, background=background) as db:
                rows = db.execute(
                    f"SELECT *,({EXTRA_REQUEST}) AS extra FROM usage_events "
                    "WHERE occurred_at<? ORDER BY occurred_at LIMIT 500", (cutoff,)).fetchall()
                deltas = {}
                if not background and rows:
                    db.execute(_HISTORY_PURGE)
                for row in rows:
                    keys = [("hour", row["occurred_at"][:13], -1)]
                    if session := row["session_key"]:
                        keys.append(("session", session, -1))
                        if not background and row["integration_id"]:
                            axis = "extra:" if row["extra"] else "direct:"
                            keys.append((axis + session, row["integration_id"], 1))
                    for axis, bucket, sign in keys:
                        values = deltas.setdefault((axis, bucket), [0] * len(COUNTERS))
                        for index, field in enumerate(COUNTERS):
                            values[index] += sign * row[field]
                for (axis, bucket), values in deltas.items():
                    _delta(db, axis, bucket, values)
                db.executemany("DELETE FROM usage_events WHERE event_id=?", [(r["event_id"],) for r in rows])
                deleted += len(rows)
                if len(rows) < 500:
                    db.execute("DELETE FROM usage_totals WHERE axis='hour' AND bucket<?", (cutoff,))
                    break
    return deleted
