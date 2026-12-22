"""Host authorization and non-text replay barriers for personal memory."""
from __future__ import annotations

import json
import re
import unicodedata

from run.memory import clock
from run.memory.evidence import normalize, safe_body
from run.memory.sqlite_support import content_hash
from run.memory.validation import normalize_memory_filename
from run.memory.work import digest

# Reject uncertainty, not just quoted blocks. Examine the enclosing speech act:
# the proposal may have copied a true substring out of an explicit denial.
_AMBIGUOUS = re.compile(
    r"[?？]|(?:有人|别人|他说|她说|听说|据说|转述|转发|引用|原文|举例|例如|假如|假设|如果|是否|"
    r"开玩笑|不是我|并非|没要求|从未要求|不要记|不用记|别记|不必记|不希望|没有说|未要求|"
    r"不代表|并不|不是要求|这不是|不是说|并没有|不是让|不是要|别当真|说我|给你的话|"
    r"(?:但是|但|不过|可是)[，, ]*(?:别|不要|并非|不是|没有)|只是(?:玩笑|举例|转述))|"
    r"(?:gpt|模型|助手|智能体|对方|他|她)(?:说|建议|认为|回复|[:：])|"
    r"\b(?:hypothetically|suppose|someone said|not my request|do not remember|don't remember)\b",
    re.I,
)
_NO_CAPTURE = re.compile(r"(?:别|不要|不必|不许|不用|请勿)(?:把.{0,18})?(?:记住|记下|记录|记入|保存|写入|存入|写进|存进|加入)(?:.{0,8}记忆)?|本次不记|(?:别记|不要记|这次不记)(?:[，,。！!：: ]|$)|不留记忆|don't remember", re.I)
# A short-lived instruction is not permission to save a lasting preference.
# Negating a behaviour ("报告不要用表情") is not a storage restriction.
_TEMPORARY = re.compile(
    r"(?:别|不要|不必|不许|不用|请勿|不能|禁止|不)(?:再)?(?:永久|长期|一直)(?:地)?(?:记|保留|保存|存|写入)|"
    r"(?:仅|只)(?:限|在|用于|保留到|记到)?(?:本次|这次|今天|今日|这轮|本轮|本会话|当前会话)|"
    r"(?:本次|这次|今天|今日|本轮|这轮)(?:先|临时(?!记忆)|暂时|用|使用|改用)|(?:临时(?!记忆)|暂时)(?:使用|用|改|记|保留|保存)|"
    r"(?:记住|记下|牢记)[，,：: ]*(?:今天|今日|这次|本次|临时(?!记忆)|暂时|这轮|本轮)|(?:只|仅)(?:用一次|记一次|限本轮)|"
    r"\b(?:only (?:today|this time)|do not (?:store|save) permanently)\b", re.I,
)
_REPLACE = re.compile(r"(?:请)?(?:把|将)永久记忆「([^「」]+)」(?:改为|改成|修改为)「([^「」]+)」[。！!]?")
_TEMP_EDIT = re.compile(
    r"(?:请|麻烦)?(?:你|帮我)?(?:把|将)\s*临时记忆\s*(\S.{0,106}?)(?:修改为|修正为|改为|改成)\s*(\S.*?)[。！!]?"
)
_UPGRADE = re.compile(r"(?:请)?(?:把|将)记忆「([^「」]+)」(?:改为|改成|修改为)「([^「」]+)」并永久记住[。！!]?")
_RETAIN = re.compile(r"^(?:请|麻烦)?(?:你|帮我)?(?:务必|一直|要|永久|长期|以后)?(?:记住|记下|牢记|保存到永久记忆|写入永久记忆|重新记住|以后都|今后都|从今以后|remember\b)", re.I)
_FORGET = re.compile(r"^(?:请|麻烦)?(?:你|帮我)?(?:忘记|忘掉|清除记忆|删除记忆|删掉记忆|forget\b)", re.I)
# Passive extraction must not learn a maintenance command as a personal preference.
# Online memory tools do not parse the conversation.
_MAINTENANCE = re.compile(
    r"(?:(?:有些|部分)?记忆(?:过期|重复|错配)了?[，,。 ]*)?"
    r"(?:请|麻烦|能否|能不能|可不可以|可以|能)?(?:你)?(?:帮我|帮忙|给我)?"
    r"(?:把|将)?(?:我的)?(?:临时)?(?:记忆碎片|记忆|重复项|错配)?"
    r"(?:整理|清理|修复|合并|归档|精简|分类|去重)(?:一下|下)?"
    r"(?:我的)?(?:临时)?(?:记忆碎片|记忆)?(?:重复项|错配|碎片)?(?:可以吗|好吗|吗|吧|呢)?[。！!？?]?"
)


def no_capture(text):
    return bool(_NO_CAPTURE.search(text))


def memory_read_only(text):
    # An explicit preference like “记住，写报告不要修改原件” restricts
    # the behaviour being remembered, not the act of remembering it.
    if (_RETAIN.match(text.strip()) and "记忆" not in text and "只读" not in text
            and not re.search(r"仅|只(?:看|查|诊断|检查)", text)):
        return False
    return bool(re.search(
        r"(?:只|仅)(?:做|需|要|进行)?(?:读|看|查|预览|分析|审核|检查|回顾|诊断|排查|说明)"
        r"|^\s*(?:请|麻烦|能否|能|可以)?(?:帮我|帮忙)?(?:初步)?(?:诊断|排查|说明状况)"
        r"(?!.*(?:并|并且|然后|再|后|同时)(?:整理|修复|清理|更正))"
        r"|(?:请勿|禁止|不许|不要|不用|不能|别|不)(?:再|做|动|去|进行)?"
        r"(?:任何|自动|直接|主动)?(?:删|归档|整理|修复|改|修改|变更|动|清理|操作|写入|迁移|合并|忘记|移除)"
        r"|(?:read.only|do not (?:delete|remove|edit|change|modify))", text, re.I))


def temporary_only(text):
    return bool(_TEMPORARY.search(text))


def _clear_statement(text):
    if not isinstance(text, str) or not text or _AMBIGUOUS.search(text) or no_capture(text):
        return False
    return not re.search(r"^[“「『《]|(?:只是|仅仅是|就当).{0,5}(?:玩笑|示例|例子|假设)|(?:并非|不算|没有).{0,6}(?:要求|同意|授权)", text.strip())


def admissible(text):
    return bool(_clear_statement(text) and not memory_read_only(text)
                and not _MAINTENANCE.fullmatch(text.strip())
                and not _TEMP_EDIT.fullmatch(text.strip()))


def restricted_memory_context(previous):
    """Ordinary guidance cannot grant write authority for an earlier ambiguous statement."""
    return any(not admissible(text) or temporary_only(text) for text in previous)


def requested(text, *, forget=False):
    text = safe_body(text, role="user").strip()
    if not admissible(text):
        return False
    if not forget and temporary_only(text):
        return False
    return bool((_FORGET if forget else _RETAIN).match(text))


def authorizes(text, target, *, forget=False, replace=None, upgrade=False):
    """A trusted action is scoped to the requested value, not an entire batch."""
    if replace is not None:
        # An add grant is never a replacement grant, even with an exact body match.
        body = safe_body(text, role="user").strip()
        match = (_UPGRADE if upgrade else _REPLACE).fullmatch(body)
        return bool(match and admissible(body) and not temporary_only(body)
                    and match[1].removesuffix(".md") == replace.removesuffix(".md")
                    and match[2] == target)
    if not requested(text, forget=forget):
        return False
    def canonical(value):
        # Sign, emoji and non-Latin characters can change the meaning of an agreement.
        value = unicodedata.normalize("NFKC", str(value)).strip().rstrip("。!！")
        return (value.removesuffix(".md") if forget else value).strip()
    wanted = canonical(target).removeprefix("用户")
    body = safe_body(text, role="user").strip()
    clause = (_FORGET if forget else _RETAIN).sub("", body, count=1).strip(" ，,。！!：:")
    # Do not grant a substring of a negative, conditional or compound request.
    if re.search(r"[。；;\n]|但是|除外|而不是|仅本次|本次先|这次先", clause):
        return False
    message = canonical(clause)
    return bool(wanted and message in {wanted, "我" + wanted, "用户" + wanted,
                                       "以后" + wanted, "今后" + wanted})


def explicit_grant(batch, candidate, target, *, forget=False, replace=None, upgrade=False):
    if batch is None or candidate.get("explicit") is not True:
        return False
    quote = normalize(candidate.get("evidence"))
    return bool(quote and any(
        quote in normalize(batch.statements.get(n))
        and authorizes(batch.statements.get(n), target, forget=forget, replace=replace, upgrade=upgrade)
        for n in candidate.get("evidence_rounds") or [] if type(n) is int
    ))


def card_key(identity, card_id):
    return digest(["raw", *identity, card_id])


def blocked(db, tokens):
    return any(db.execute("SELECT 1 FROM memory_retired WHERE token=?", (token,)).fetchone()
               for token in tokens)


def retired_cards(root, user, identity, evidence):
    from run.memory.store import connection
    with connection(root, user) as db:
        paused = {r[0] for r in db.execute(
            """SELECT s.card_id FROM memory_source_cards s JOIN memory_fragments m ON s.fragment_id=m.id
               WHERE m.paused=1 AND s.source=? AND s.session_id=? AND s.generation=?""", identity)}
        return paused | {item["card_id"] for item in evidence
                if blocked(db, [card_key(identity, item["card_id"])])}


def matches_snapshot(row, ident, revision):
    return (ident == f"f{row['id']}" and type(revision) is int and revision == row["revision"])


def _archive_keys(filename, hashed):
    return ("archive_name:" + digest(filename.casefold()), "archive_body:" + hashed)


def record_withdrawal(db, row, now):
    # Unlike an owner revocation, this only fences delayed extraction, not a new observation.
    db.executemany("INSERT OR REPLACE INTO memory_meta VALUES(?,?)",
                   [(key, clock.iso(now)) for key in _archive_keys(row["filename"], row["content_hash"])])


def _predates_withdrawal(db, filename, content, batch, candidate):
    stamp = db.execute("SELECT max(value) FROM memory_meta WHERE key IN (?,?)",
                       _archive_keys(filename, content_hash(content))).fetchone()[0]
    if stamp is None:
        return False
    floor = clock.parse_time(stamp)
    if floor is None:
        return True
    rounds = candidate.get("evidence_rounds")
    if not batch or not rounds:
        return True
    for seq in rounds:
        day = batch.cards[seq][4]
        recorded = clock.parse_time(batch.recorded.get(seq))
        if day < clock.local_day(floor) or (day == clock.local_day(floor) and (
                not recorded or clock.local_day(recorded) != day or recorded <= floor)):
            return True
    return False


def _retirement_keys(name, hashed):
    return (digest(["name", name.casefold()]), digest(["body", hashed]))


def retirement_filter(db):
    """Bulk reads share one paused set. Only indexed token probes remain per active row."""
    paused = {r[0] for r in db.execute("SELECT content_hash FROM memory_fragments WHERE paused")}
    has_retired = db.execute("SELECT 1 FROM memory_retired LIMIT 1").fetchone() is not None

    def excluded(row):
        # filename_key is unique; an active row cannot share a paused row's name.
        return row["content_hash"] in paused or (
            has_retired and blocked(db, _retirement_keys(row["filename_key"], row["content_hash"])))

    return excluded


def retired(db, filename, content, batch=None, candidate=None):
    if candidate is not None and _predates_withdrawal(db, filename, content, batch, candidate):
        return True
    keys = _retirement_keys(filename, content_hash(content))
    dates = []
    if batch and candidate:
        for seq in candidate.get("evidence_rounds") or []:
            if type(seq) is int and seq in batch.cards:
                if blocked(db, [card_key(batch.identity, batch.cards[seq][0])]):
                    return True
                if date := batch.recorded.get(seq):
                    dates.append(date)
    if db.execute("SELECT 1 FROM memory_fragments WHERE paused AND (filename_key=? OR content_hash=?)",
                  (filename.casefold(), content_hash(content))).fetchone():
        return True
    barrier = db.execute("SELECT MAX(retired_at) FROM memory_retired WHERE token IN (?,?)", keys).fetchone()[0]
    if not barrier:
        return False
    return not (candidate and dates and min(dates) > barrier and len(dates) == len(candidate["evidence_rounds"])
                and explicit_grant(batch, candidate, content))


def _retire_lineage(db, key_name, row, tokens):
    """Trace structural parents newest first; do not leave re-exportable copies or replayable aliases."""
    current_id = row["id"] if row is not None else None
    ancestors = {current_id} if current_id is not None else set()
    entries = db.execute("""SELECT work_key,payload_json FROM memory_work_items
        WHERE work_type='archive' AND work_key LIKE 'defrag:%' ORDER BY item_id DESC""").fetchall()
    for key, payload in entries:
        job = json.loads(payload)
        withdrawn = job.get("action") == "withdraw" and job["fragment"]["filename_key"] == key_name
        if not withdrawn and not ancestors.intersection(job.get("target_ids", [])):
            continue
        source = job["fragment"]
        ancestors.add(source["id"])
        if not db.execute("SELECT 1 FROM memory_fragments WHERE filename_key=? AND id!=?",
                          (source["filename_key"], current_id or -1)).fetchone():
            tokens.add(digest(["name", source["filename_key"]]))
        tokens.add(digest(["body", source["content_hash"]]))
        tokens.update(card_key((c["source"], c["session_id"], c["generation"]), c["card_id"])
                      for c in job.get("memory_source_cards", []))
        tokens.update(c["event"] for c in job.get("memory_consumed", []))
        db.execute("DELETE FROM memory_work_items WHERE work_key=?", (key,))


def retire_pending(db, filename, row=None):
    """Revoke queued work too, including a job that rolled back before its first insert."""
    key = filename.casefold()
    tokens = {digest(["name", key])}
    _retire_lineage(db, key, row, tokens)
    for entry in db.execute("""SELECT work_key,work_type,payload_json FROM memory_work_items
                               WHERE work_type IN ('candidate','extraction','skill','archive')""").fetchall():
        if entry["work_type"] == "candidate" and key.removesuffix(".md") not in entry["payload_json"].casefold():
            continue
        job = json.loads(entry["payload_json"])
        if entry["work_type"] == "candidate":
            for i, candidate in enumerate(job["candidates"]):
                if not isinstance(candidate, dict):
                    continue
                raw = candidate.get("filename") or candidate.get("target")
                if not raw:
                    raw = str(candidate.get("memory_ref") or "").partition(":")[2]
                try:
                    name = normalize_memory_filename(raw).casefold()
                except RuntimeError:
                    continue
                if name == key:
                    tokens.update(job.get("bindings", {}).get(str(i), []))
                    if candidate.get("content"):
                        tokens.add(digest(["body", content_hash(candidate["content"])]))
                    job["candidates"][i] = {"action": "retired"}
            for result in job.get("results", []):
                for field, values in list(result.items()):
                    if isinstance(values, list):
                        result[field] = [v for v in values if filename not in str(v)]
            db.execute("UPDATE memory_work_items SET payload_json=? WHERE work_key=?",
                       (json.dumps(job, ensure_ascii=False), entry["work_key"]))
        elif (entry["work_type"] == "extraction" and (filename in entry["payload_json"]
              or row is not None and json.dumps(row["content"], ensure_ascii=False) in entry["payload_json"])
              or entry["work_type"] == "skill" and any(
                  s["filename"].casefold() == key for s in job.get("current_sources", []))
              or entry["work_type"] == "archive" and job.get("fragment", {}).get("filename_key") == key):
            db.execute("DELETE FROM memory_work_items WHERE work_key=?", (entry["work_key"],))
    db.execute("DELETE FROM memory_operations WHERE instr(result_json,?)", (filename,))
    stamp = clock.iso(clock.current_time())
    db.executemany("INSERT OR REPLACE INTO memory_retired VALUES(?,?)", [(t, stamp) for t in tokens])
    db.execute("""INSERT INTO memory_meta VALUES('control_epoch','1')
                  ON CONFLICT(key) DO UPDATE SET value=value+1""")


def forget_row(db, row):
    """Retire source identities before FK cascades erase their coordinates."""
    ident = row["id"]
    retire_pending(db, row["filename"], row)
    tokens = [digest(["name", row["filename_key"]]), digest(["body", row["content_hash"]])]
    tokens.extend(card_key((source, session, generation), card)
                  for source, session, generation, card in db.execute(
                      "SELECT source,session_id,generation,card_id FROM memory_source_cards WHERE fragment_id=?",
                      (ident,)))
    tokens.extend(r[0] for r in db.execute("SELECT event FROM memory_consumed WHERE fragment_id=?", (ident,)))
    stamp = clock.iso(clock.current_time())
    db.executemany("INSERT OR REPLACE INTO memory_retired VALUES(?,?)", [(t, stamp) for t in tokens])
    db.execute("UPDATE memory_fact_replacements SET newer_text='',newer_hash='',newer_card='' WHERE newer_id=?",
               (ident,))
    # A legacy duplicate report may still contain the forgotten filename.
    db.execute("DELETE FROM memory_meta WHERE key='defrag_duplicate_report'")
    if db.execute("SELECT 1 FROM memory_important_sources WHERE fragment_id=?", (ident,)).fetchone():
        db.execute("DELETE FROM memory_portrait")
    # Completed extraction pages may contain copies of source text and tool receipts.
    db.execute("DELETE FROM memory_fragments WHERE id=?", (ident,))
