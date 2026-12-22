"""History coordinates of memory formation. No RAW or memory body in this read path."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging

from run.memory.store import connection, database_path


_LOG = logging.getLogger(__name__)
_IDENTITY = "source, session_id, generation"
_CARD_JOIN = """
    JOIN history.context_cards c ON c.card_id=m.card_id AND c.seq=m.seq
        AND c.raw_kind=m.raw_kind AND c.raw_level=m.raw_level
    LEFT JOIN history.card_integrations i ON i.integration_id=c.integration_id
        AND i.session_key=c.session_key
"""
_CARD_MATCH = """
    c.session_key=s.session_key AND COALESCE(json_extract(i.record_json,'$.withdrawn'),0)!=1
        AND (m.fragment_id,m.source,m.session_id,m.generation)
          =(a.fragment_id,a.source,a.session_id,a.generation)
"""
_ARCHIVES = f"""
    FROM memory_source_archives a JOIN history.card_sessions s USING (source, session_id, generation)
    WHERE a.fragment_id=? AND s.lifecycle!='deleted' AND s.last_seq>0
        AND (a.unassigned=1 OR EXISTS (SELECT 1 FROM memory_source_cards m {_CARD_JOIN} WHERE {_CARD_MATCH}))
"""


@dataclass(frozen=True, slots=True)
class HistorySourceBatch:
    identity: tuple[str, str, str]
    archive_date: str
    cards: dict[int, tuple[str, int, str, str | None, str]]
    # Host-owned, transient. Never serialize RAW into the provenance table.
    statements: dict[int, str] = field(default_factory=dict)
    recorded: dict[int, str] = field(default_factory=dict)
    # Only a host re-read of the RAW cards establishes a comparable sequence.
    verified_order: bool = False
    requires_target: frozenset[int] = frozenset()


def _date(timestamp: str) -> str:
    from run.memory import local_day
    return local_day(datetime.fromisoformat(timestamp))


def capture_history_sources(db, session, evidence, candidates) -> HistorySourceBatch:
    """Run under the existing history claim lock; never trust IDs in a candidate."""
    wanted = {seq for candidate in candidates if isinstance(candidate, dict)
              and isinstance(candidate.get("evidence_rounds"), list)
              for seq in candidate["evidence_rounds"] if type(seq) is int and seq > 0}
    from run.memory.control import restricted_memory_context
    restricted = set()
    requires_target = set()
    # Previous context-only user cards still constrain later guidance in this integration.
    for item in evidence:
        integration = item["integration_id"]
        if integration in restricted and item["seq"] in wanted:
            requires_target.add(item["seq"])
        if restricted_memory_context(m["content"] for m in item["messages"] if m["role"] == "user"):
            restricted.add(integration)
    submitted = {item["seq"]: item for item in evidence
                 if item["seq"] in wanted and not item.get("context_only")}
    cards = {}
    statements = {}
    recorded = {}
    if submitted:
        for row in db.execute(
            "SELECT c.* FROM context_cards c "
            "LEFT JOIN card_integrations i ON i.integration_id=c.integration_id AND i.session_key=c.session_key "
            "WHERE c.session_key=? AND c.seq BETWEEN ? AND ? "
            "AND COALESCE(json_extract(i.record_json,'$.withdrawn'),0)!=1",
            (session["session_key"], min(submitted), max(submitted)),
        ):
            item = submitted.get(row["seq"])
            if item and row["card_id"] == item["card_id"]:
                from run.cards import Card
                from run.memory.evidence import narrative_record
                actual = narrative_record(Card.from_row(row))
                if not actual or actual.get("context_only") or actual["messages"] != item["messages"]:
                    continue
                from run.memory import clock
                try:
                    stamp = datetime.fromisoformat(row["created_at"])
                except (ValueError, TypeError):
                    continue
                if stamp.tzinfo is None or stamp > clock.current_time():
                    continue
                recorded[row["seq"]] = clock.iso(stamp)
                if row["raw_kind"] == "user_text":
                    statements[row["seq"]] = actual["messages"][0]["content"]
                cards[row["seq"]] = (row["card_id"], row["seq"], row["raw_kind"],
                                     row["raw_level"], _date(row["created_at"]))
    return HistorySourceBatch((session["source"], session["session_id"], session["generation"]),
                              _date(session["created_at"]), cards, statements, recorded, verified_order=True,
                              requires_target=frozenset(requires_target))


def registered_cards(batch, candidate):
    """None means accepted evidence went stale; an empty tuple means no binding."""
    rounds = candidate.get("evidence_rounds")
    if batch is None or not rounds:
        return ()
    if not isinstance(rounds, list):
        return None
    cards = []
    for seq in rounds:
        card = batch.cards.get(seq) if type(seq) is int else None
        if card is None:
            return None
        # Older RAW user cards can lack a level. They keep their old memory behavior without a new address.
        if card[3] is not None:
            cards.append(card)
    return cards


def register_sources(db, fragment_id, batch, cards):
    if not cards:
        return
    key = (fragment_id, *batch.identity)
    db.execute("INSERT INTO memory_source_state VALUES(?) ON CONFLICT DO NOTHING", (fragment_id,))
    db.execute(
        "INSERT INTO memory_source_archives(fragment_id,source,session_id,generation,archive_date) "
        "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING", (*key, batch.archive_date),
    )
    db.executemany("INSERT INTO memory_source_cards VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                   [(*key, *card) for card in cards])


def merge_history_sources(db, source_id, target_id):
    db.execute("INSERT INTO memory_source_state SELECT ? FROM memory_source_state WHERE fragment_id=? "
               "ON CONFLICT DO NOTHING", (target_id, source_id))
    db.execute(f"INSERT INTO memory_source_archives SELECT ?,{_IDENTITY},archive_date,unassigned "
               "FROM memory_source_archives WHERE fragment_id=? "
               f"ON CONFLICT(fragment_id,{_IDENTITY}) DO UPDATE SET "
               "unassigned=max(memory_source_archives.unassigned,excluded.unassigned)", (target_id, source_id))
    db.execute(f"INSERT INTO memory_source_cards SELECT ?,{_IDENTITY},card_id,seq,raw_kind,raw_level,evidence_date "
               "FROM memory_source_cards WHERE fragment_id=? ON CONFLICT DO NOTHING", (target_id, source_id))


def split_source_archives(db, fragment_id):
    return db.execute(f"SELECT {_IDENTITY},archive_date FROM memory_source_archives WHERE fragment_id=?",
                      (fragment_id,)).fetchall()


def inherit_source_archives(db, fragment_id, archives, *, had_sources):
    if had_sources:
        db.execute("INSERT INTO memory_source_state VALUES(?)", (fragment_id,))
    db.executemany("INSERT INTO memory_source_archives VALUES(?,?,?,?,?,1)",
                   [(fragment_id, *archive) for archive in archives])


def had_history_sources(db, fragment_id):
    return db.execute("SELECT 1 FROM memory_source_state WHERE fragment_id=?", (fragment_id,)).fetchone() is not None


def _attach_history(db, root, user):
    from run.cards import READABLE_CARD_SCHEMAS, card_database_path
    from run.infra import SchemaMigrationError
    path = card_database_path(root, user)
    if not path.is_file():
        return False
    if not any(r[1] == "history" for r in db.execute("PRAGMA database_list")):
        db.execute("ATTACH DATABASE ? AS history", (path.as_uri() + "?mode=ro",))
    # Only RAW and integration identity are consulted, not VIEW references or usage logs.
    if db.execute("PRAGMA history.user_version").fetchone()[0] not in READABLE_CARD_SCHEMAS:
        raise SchemaMigrationError("CardStream schema 需要由运行入口显式初始化或升级")
    return True


def _selector(memory_ref, tier, filename):
    from run.memory import MemoryError, TIERS, normalize_memory_filename
    try:
        if memory_ref:
            ref_tier, sep, ref_name = memory_ref.partition(":")
            if not sep or (tier and tier != ref_tier) or (filename and
                    normalize_memory_filename(filename).casefold() != normalize_memory_filename(ref_name).casefold()):
                raise ValueError("memory_ref 必须是精确引用，且与 tier / filename 一致")
            tier, filename = ref_tier, ref_name
        if tier not in TIERS or not filename:
            raise ValueError("溯源需要普通记忆的 memory_ref 或 tier / filename")
        return tier, normalize_memory_filename(filename)
    except MemoryError as exc:
        raise ValueError(str(exc)) from None


def _archive_page(db, row, limit, offset):
    key = (row["fragment_id"], row["source"], row["session_id"], row["generation"])
    cards = db.execute(
        f"SELECT m.card_id,m.seq,m.raw_kind,m.raw_level,m.evidence_date "
        "FROM memory_source_archives a JOIN history.card_sessions s USING (source,session_id,generation) "
        f"JOIN memory_source_cards m {_CARD_JOIN} "
        f"WHERE (a.fragment_id,a.source,a.session_id,a.generation)=(?,?,?,?) AND {_CARD_MATCH} "
        "ORDER BY m.seq,m.card_id LIMIT ? OFFSET ?", (*key, limit + 1, offset),
    ).fetchall()
    return [{**dict(card), "role": "user" if card["raw_kind"] == "user_text" else "assistant"}
            for card in cards[:limit]], offset + limit if len(cards) > limit else None


def replacement_evidence(db, fragment_id: int, card_id: str) -> bool:
    """Check the exact registered user card without loading its text."""
    if not card_id:
        return False
    return db.execute(
        "SELECT 1 FROM memory_source_archives a "
        "JOIN history.card_sessions s USING (source,session_id,generation) "
        f"JOIN memory_source_cards m {_CARD_JOIN} "
        f"WHERE a.fragment_id=? AND s.lifecycle!='deleted' AND s.last_seq>0 AND {_CARD_MATCH} "
        "AND m.raw_kind='user_text' AND m.card_id=? LIMIT 1",
        (fragment_id, card_id),
    ).fetchone() is not None


def read_memory_sources(root, user, *, memory_ref="", tier="", filename="",
                        archive_id="", limit=20, offset=0):
    from run.history import archive_identity, archive_token
    tier, filename = _selector(memory_ref, tier, filename)
    if type(limit) is not int or not 1 <= limit <= 50 or type(offset) is not int or not 0 <= offset <= 1_000_000:
        raise ValueError("溯源 limit 必须在 1～50，offset 必须在 0～1000000")
    identity = archive_identity(root, user, archive_id) if archive_id else None
    if not database_path(root, user).is_file():
        return None
    with connection(root, user) as db:
        registered = db.execute(
            "SELECT id,filename FROM memory_fragments WHERE paused=0 AND tier=? AND filename_key=?", (tier, filename.casefold()),
        ).fetchone()
        if registered is None:
            return None
        fragment_id = registered["id"]
        filename = registered["filename"]
        result = {"memory_ref": f"{tier}:{filename}", "tier": tier, "filename": filename,
                  "status": "no_registration", "has_sources": False, "total_archives": 0,
                  "archives": [], "next_offset": None}
        if not had_history_sources(db, fragment_id):
            return result
        result["status"] = "sources_unavailable"
        if not db.execute("SELECT 1 FROM memory_source_archives WHERE fragment_id=? LIMIT 1",
                          (fragment_id,)).fetchone():
            return result
        if not _attach_history(db, root, user):
            return result
        count = db.execute(f"SELECT count(*) {_ARCHIVES}", (fragment_id,)).fetchone()[0]
        if not count:
            return result
        result.update(status="available", has_sources=True, total_archives=count)
        columns = "a.fragment_id,a.source,a.session_id,a.generation,a.archive_date,a.unassigned"
        if identity:
            rows = db.execute(f"SELECT {columns} {_ARCHIVES} AND (a.source,a.session_id,a.generation)=(?,?,?)",
                              (fragment_id, *identity)).fetchall()
        else:
            rows = db.execute(f"SELECT {columns} {_ARCHIVES} "
                              "ORDER BY a.archive_date DESC,a.source,a.session_id,a.generation LIMIT ? OFFSET ?",
                              (fragment_id, limit, offset)).fetchall()
            result["next_offset"] = offset + limit if offset + limit < count else None
        for row in rows:
            key = row["source"], row["session_id"], row["generation"]
            cards, next_card_offset = _archive_page(db, row, limit if identity else 5, offset if identity else 0)
            result["archives"].append({
                "archive_id": archive_token(root, user, *key), "source": key[0], "session_id": key[1],
                "archive_date": row["archive_date"],
                "card_attribution_unresolved": bool(row["unassigned"] and not cards and not (identity and offset)),
                "cards": cards, "next_card_offset": next_card_offset,
            })
        return result


def _delete_archives(root, user, identities):
    if not identities or not database_path(root, user).is_file():
        return 0
    with connection(root, user, write=True) as db:
        return db.executemany("DELETE FROM memory_source_archives WHERE (source,session_id,generation)=(?,?,?)",
                              identities).rowcount


def revoke_purged_memory_sources(root, user, identities):
    """Called after history COMMIT. A later sweep can recover any missed cleanup."""
    try:
        _delete_archives(root, user, identities)
    except Exception:
        _LOG.exception("历史已删除，记忆来源待维护对账（%s）", user)


def reconcile_memory_sources(root, user):
    """Reconcile with authoritative generations, without scanning RAW or hidden history."""
    if not database_path(root, user).is_file():
        return 0
    with connection(root, user) as db:
        if not db.execute("SELECT 1 FROM memory_source_archives LIMIT 1").fetchone():
            return 0
        if not _attach_history(db, root, user):
            return 0
        rows = db.execute(
            "SELECT DISTINCT a.source,a.session_id,a.generation FROM memory_source_archives a "
            "JOIN history.card_sessions s USING(source,session_id) "
            "WHERE s.generation!=a.generation OR (s.lifecycle='deleted' AND s.last_seq=0) LIMIT 200"
        ).fetchall()
    return _delete_archives(root, user, rows)


def awaiting_evidence(db, store):
    """Never force a new extraction. Protect only a queued window from this provenance."""
    from run.memory.rules import memory_extraction_mode
    if memory_extraction_mode(store.config) == "disabled" or not _attach_history(db, store.root, store.user):
        return set()
    return {r[0] for r in db.execute("""
        SELECT DISTINCT a.fragment_id FROM memory_source_archives a
        JOIN memory_fragments f ON a.fragment_id=f.id
        JOIN history.card_sessions s USING(source,session_id,generation)
        WHERE f.expires_at IS NOT NULL AND s.lifecycle!='deleted'
          AND json_extract(s.record_json,'$.memory_status') IN ('queued','processing','failed')
          AND EXISTS (SELECT 1 FROM history.context_cards c
                      WHERE c.session_key=s.session_key AND c.raw_kind='user_text'
                      AND c.seq>s.memory_processed_seq
                      AND c.seq<=coalesce(json_extract(s.record_json,'$.memory_target_seq'),s.last_seq)
                      AND c.created_at>=f.tier_entered_at AND c.created_at<f.expires_at)
    """)}
