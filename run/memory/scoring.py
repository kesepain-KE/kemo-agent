"""One deterministic clock and evidence gate for every extraction writer."""
from __future__ import annotations

from datetime import datetime

from run.memory import clock, rules
from run.memory.control import card_key
from run.memory.work import digest


def observations(batch, candidate, now):
    if batch is None:
        return []
    today = clock.local_day(now)
    return sorted({(card[4], seq, card_key(batch.identity, card[0]))
                   for seq in candidate.get("evidence_rounds", [])
                   if type(seq) is int and (card := batch.cards.get(seq))
                   and card[2] == "user_text" and card[4] <= today})


def _recorded(raw, day):
    try:
        when = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo is not None and clock.local_day(when) == day else None


def evidence_floor(db, row):
    floor = None
    order = None
    if row is not None:
        floor = clock.parse_time(row["evidence_at"])
        order = row["evidence_order"]
        if floor is None:
            day = db.execute("SELECT max(evidence_day) FROM memory_consumed WHERE fragment_id=?",
                             (row["id"],)).fetchone()[0]
            floor = clock.parse_time(row["content_updated_at"])
            if day and (not floor or clock.local_day(floor) <= day):
                floor, order = clock.midnight(day), "day"
    return floor, order


def structural_floor(db, *rows):
    """A structural change cannot provide a new RAW event or make a partial day more precise."""
    stamps = [(when, order) for when, order in (evidence_floor(db, r) for r in rows) if when]
    if not stamps:
        return None, None
    latest = max(when for when, _ in stamps)
    day = clock.local_day(latest)
    partial = any(clock.local_day(when) == day and
                  (order == "day" or (not order and when == clock.midnight(day))) for when, order in stamps)
    return clock.iso(latest), "day" if partial else None


def latest_evidence(db, row, events, batch):
    """Return the newest provable RAW watermark, independent of queue arrival."""
    if not events:
        return None, None
    floor, order = evidence_floor(db, row)
    floor_day = clock.local_day(floor) if floor else None
    scope = digest(batch.identity) if batch.verified_order and all(batch.identity) else None
    prior_scope, _, prior_seq = (order or "").partition(":")
    stamps = []
    for day, seq, event in events:
        if row is not None and (not valid_at(row, day) or db.execute(
                "SELECT 1 FROM memory_consumed WHERE event=? AND fragment_id=?", (event, row["id"])).fetchone()):
            continue
        when = _recorded(batch.recorded.get(seq), day)
        if floor_day and day < floor_day:
            continue
        if floor is not None and day == floor_day:
            # Old day-only rows used Beijing midnight without an explicit precision flag.
            if when is None or order == "day" or (not order and floor == clock.midnight(day)):
                continue
            if when < floor:
                continue
            if when == floor and not (scope and scope == prior_scope and prior_seq.isdecimal()
                                      and seq > int(prior_seq)):
                continue
        stamps.append((when or clock.midnight(day), when is not None, seq))
    if not stamps:
        return None, None
    stamp, precise, seq = max(stamps)
    anchor = f"{scope}:{seq}" if scope else None
    return clock.iso(stamp), anchor if precise else "day"


def valid_at(row, day):
    start = clock.parse_time(row["tier_entered_at"])
    return bool(start and day >= clock.local_day(start) and clock.is_active(row, clock.midnight(day)))


def apply_observations(store, db, row, events, now, *, created=False, changed=False):
    added, locked, skipped = [], [], []
    if not events:
        return [], [], ["missing_evidence_date"]
    ident = row["id"]
    for day, seq, event in events:
        row = db.execute("SELECT * FROM memory_fragments WHERE id=?", (ident,)).fetchone()
        tier, domain = row["tier"], row["domain"]
        if tier == "permanent":
            break
        if not valid_at(row, day):
            skipped.append("outside_tier_evidence_window")
            continue
        if not db.execute("INSERT OR IGNORE INTO memory_consumed VALUES(?,?,?)",
                          (event, ident, day)).rowcount:
            locked.append(day)
            continue
        if created:
            # Creation consumes an event, not the whole day.
            created = False
            continue
        if db.execute("SELECT 1 FROM memory_weight_events WHERE fragment_id=? AND evidence_date=?",
                      (ident, day)).fetchone():
            locked.append(day)
            continue
        if domain == "state":
            if changed and day == events[-1][0]:
                store._refresh_state_expiry(db, row, clock.midnight(day))
            continue
        rule = store.rules[tier]
        threshold = rules.memory_upgrade_threshold(store.config, tier, domain)
        capped = domain == "relation" and tier == "half_year"
        if not capped and not threshold:
            skipped.append("automatic_promotion_disabled")
            continue
        if capped:
            if not db.execute("INSERT OR IGNORE INTO memory_weight_events "
                              "(fragment_id,evidence_date,reason,source,created_at) VALUES(?,?,'renewal','user',?)",
                              (ident, day, clock.iso(now))).rowcount:
                locked.append(day)
                continue
            extend = rule.days
        else:
            if not store._touch_row(db, row, now, reason="history_evidence", evidence_date=day,
                                    evidence_source="user"):
                locked.append(day)
                continue
            added.append(day)
            if row["weight"] + 1 >= threshold:
                store._promote_row(db, row, rule.next, clock.midnight(day))
                continue
            # E is inclusive. E = max(E, D + P) becomes D + P + 1 exclusive.
            assert threshold is not None
            extend = threshold + 1
        if extend and row["expires_at"]:
            db.execute("UPDATE memory_fragments SET expires_at=max(expires_at,?),revision=revision+1 "
                       "WHERE id=?", (clock.deadline(day, extend), ident))
    return added, locked, skipped
