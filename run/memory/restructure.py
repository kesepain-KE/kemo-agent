"""Extractive rewrites only: the model chooses sources, never authors replacement facts."""
from __future__ import annotations

import json
import re

from run.memory.control import admissible, retired, temporary_only
from run.memory.defrag import _rank, archive_before, can_merge_duplicate, merge_rows, redirect_segments, rewrite
from run.memory.replacements import fragment_ref
from run.memory.sqlite_promotion import split_row
from run.memory.validation import contains_sensitive_credential, validate_memory_fragment_size


# An isolated clause can invert the meaning of reported speech, exceptions or constraints.
_QUALIFIER = re.compile(
    r"不|没|勿|别|禁止|拒绝|取消|否认|废弃|改用|改为|取代|失效|仅限|除非|否则|以前|曾经|"
    r"但是|然而|假设|可能|暂时|未必|永远|永久|授权|必须|[「」“”《》\x22]|"
    r"\b(?:no|not|never|without|except|instead|only|formerly|if|unless|but|must|don't|can't)\b", re.I)
_VALUE = re.compile(r"^(.{1,80}?(?:地址|所在城市|颜色|型号|版本|路径|端口|名称|住址|工作地点|默认值)(?:为|是|[:：])?)(.+?)[。.]?$")
_NUMBER = re.compile(r"\d+(?:[.,:/-]\d+)*|[零一二三四五六七八九十百千万两]+(?=[层次个天月年分钟时])")


def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\n+", text) if s.strip()]


def _check_text(db, name, body):
    validate_memory_fragment_size(body, operation="自主整理")
    if (not admissible(body) or temporary_only(body) or _QUALIFIER.search(body)
            or contains_sensitive_credential(body) or retired(db, name, body)):
        raise ValueError("来源含限定语、敏感内容或退役记录")


def _dedup(items):
    return "\n".join(dict.fromkeys(items))


def _split(db, row, cuts, now):
    units = sentences(row["content"])
    if (not isinstance(cuts, list) or not 1 <= len(cuts) <= 3
            or any(type(n) is not int or not 0 < n < len(units) for n in cuts)
            or cuts != sorted(set(cuts))):
        raise ValueError("只能按原句顺序拆成 2～4 条")
    children = []
    for index, (start, stop) in enumerate(zip([0, *cuts], [*cuts, len(units)])):
        name = row["filename"] if index == 0 else f"{row['filename'][:-3][:90]}-分片{index + 1}.md"
        body = "\n".join(units[start:stop])
        if len(body) < 6 or re.match(r"^(它|其|这|该|此外|同时|并且|然后|因此|而且|也|其中|it\b|this\b)", body, re.I):
            raise ValueError("拆分后上下文不完整")
        _check_text(db, name, body)
        children.append({"filename": name, "content": body})
    if len(set(c["content"] for c in children)) < len(children):
        raise ValueError("重复内容不应拆分")
    payload = archive_before(db, row, now, action="split", keep_ref=fragment_ref(row))
    targets = split_row(db, row, row["tier"], now, children, rebind_portrait=True)
    for (_, name, _), child in zip(targets, children):
        _check_text(db, name, child["content"])
    payload["target_ids"] = [ident for ident, _, _ in targets]
    # Only the primary child inherits automatic links. Do not invent links to every sentence.
    if payload["memory_links"]:
        from run.memory.catalog import transfer_links
        transfer_links(db, payload, targets[0][0], exact=False)
    if payload["memory_important_sources"]:
        from run.memory.sqlite_important import mark_important_source
        source = payload["memory_important_sources"][0]
        ids = payload["target_ids"]
        db.execute("UPDATE memory_meta SET value=value+? WHERE key='important_view_count'", (len(ids) - 1,))
        for ident in ids:
            db.execute("INSERT INTO memory_important_sources VALUES(?,?,?)",
                       (ident, source["content_hash"], source["updated_at"]))
            mark_important_source(db, ident, "corrected")
        redirect_segments(db, row["id"], ids)
    db.execute("UPDATE memory_work_items SET payload_json=? WHERE work_key=?",
               (json.dumps(payload, ensure_ascii=False), payload["archive_key"]))
    return payload["target_ids"]


def restructure(db, action, rows, now, *, cuts=None):
    if action == "merge" and len(rows) > 1:
        # Exact duplicates need no sentence-level interpretation or rewording.
        keep, *others = sorted(rows, key=_rank)
        if all(can_merge_duplicate(db, keep, other, now) for other in others):
            for other in others:
                merge_rows(db, keep, other, now)
                keep = db.execute("SELECT * FROM memory_fragments WHERE id=?", (keep["id"],)).fetchone()
            return [keep["id"]]
    for row in rows:
        _check_text(db, row["filename"], row["content"])
    if action == "split":
        return _split(db, rows[0], cuts, now)
    if action == "compact":
        row = rows[0]
        units = sentences(row["content"])
        if len(units) == len(set(units)):
            raise ValueError("没有可无损精简的重复句")
        body = _dedup(units)
        _check_text(db, row["filename"], body)
        rewrite(db, row, body, now, action=action)
        return [row["id"]]

    keep, *others = sorted(rows, key=_rank)
    first = sentences(keep["content"])
    combined = first.copy()
    values = {}
    for row in rows:
        for unit in sentences(row["content"]):
            match = _VALUE.fullmatch(unit)
            if match:
                key, value = match.groups()
                if values.setdefault(key, value) != value:
                    raise ValueError("同一属性存在不同取值")
    for other in others:
        if (keep["domain"], keep["tier"]) != (other["domain"], other["tier"]):
            raise ValueError("不同层或域只允许关联")
        if keep["expires_at"] != other["expires_at"]:
            raise ValueError("不同期限的语义候选只允许关联")
        second = sentences(other["content"])
        if not set(second).issubset(first):
            if action == "archive":
                raise ValueError("活跃主片未完整覆盖原文，不可归档")
            if set(_NUMBER.findall(keep["content"])) != set(_NUMBER.findall(other["content"])):
                raise ValueError("数字或时点存在差异")
            combined.extend(second)
    body = keep["content"] if action == "archive" else _dedup(combined)
    _check_text(db, keep["filename"], body)
    for other in others:
        merge_rows(db, keep, other, now, body=body, action=action)
        keep = db.execute("SELECT * FROM memory_fragments WHERE id=?", (keep["id"],)).fetchone()
    return [keep["id"]]
