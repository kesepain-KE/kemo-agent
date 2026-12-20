"""Lossless, integration-local storage of content-free provider fingerprints."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Any
import zlib

from run.cards.errors import CardConflictError
from run.cards.models import json_text

FIELD = "provider_request_diagnostics"
REFERENCE = "provider_diagnostics_sha256"
_MAX_DECODED = 64 * 1024 * 1024


def matching_input_count(previous: list, current: list) -> int:
    count = 0
    for old, new in zip(previous, current):
        if old is not new and old != new:
            break
        count += 1
    return count


def compact_request_diagnostics(records: list) -> list:
    """Keep independent request headers. Only reuse an exactly equal prefix."""
    result = []
    previous = None
    for row in records:
        if (not isinstance(row, dict) or row.get("schema_version") != 1
                or not isinstance(row.get("inputs"), list) or not isinstance(row.get("sections"), dict)):
            result.append(row)
            previous = None
            continue
        stored = row
        if previous is not None:
            count = matching_input_count(previous["inputs"], row["inputs"])
            reuse_sections = row["sections"] == previous["sections"]
            if count or reuse_sections:
                stored = {**row, "schema_version": 2, "input_prefix_count": count,
                          "inputs": row["inputs"][count:]}
                if reuse_sections:
                    del stored["sections"]
        result.append(stored)
        previous = row
    return result


def iter_request_diagnostics(records: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Read v1 and v2 in order. No cross-run lookup or recursive expansion."""
    previous = None
    for row in records:
        if isinstance(row, dict) and row.get("schema_version") == 2:
            row = dict(row)
            count = row.pop("input_prefix_count", None)
            if (not isinstance(previous, dict) or previous.get("schema_version") != 1 or type(count) is not int
                    or not isinstance(previous.get("inputs"), list) or not isinstance(row.get("inputs"), list)
                    or not isinstance(previous.get("sections"), dict) or not 0 <= count <= len(previous["inputs"])):
                raise ValueError("Invalid request diagnostic prefix")
            row["schema_version"] = 1
            row["inputs"] = previous["inputs"][:count] + row["inputs"]
            if "sections" not in row:
                row["sections"] = previous["sections"]
        previous = row
        yield row


def _digest(identity: str, data: bytes) -> str:
    digest = hashlib.sha256(identity.encode("utf-8") + b"\0")
    digest.update(data)
    return digest.hexdigest()


@dataclass(frozen=True)
class DiagnosticBlock:
    integration_id: str
    size: int
    digest: str
    payload: bytes

    def insert(self, db: sqlite3.Connection) -> None:
        db.execute(
            "INSERT INTO card_request_diagnostics(integration_id,codec,raw_size,payload) "
            "VALUES(?,'zlib-json-v1',?,?)", (self.integration_id, self.size, self.payload),
        )


def _inline_records(head: dict) -> list:
    rows = head.get(FIELD, [])
    if not isinstance(rows, list):
        raise CardConflictError("内联运行诊断格式无效")
    return rows


def separate_diagnostics(identity: str, metadata: dict) -> tuple[dict, DiagnosticBlock | None]:
    """Prepare outside the writer lock. The caller commits the block and head together."""
    if REFERENCE in metadata:
        raise CardConflictError("运行诊断引用必须由存储层生成")
    records = _inline_records(metadata)
    if not records:
        return metadata, None
    packed = compact_request_diagnostics(records)
    if any(isinstance(row, dict) and row.get("schema_version") == 2 for row in records):
        # Already compressed input must be readable without a preceding integration.
        try:
            for _ in iter_request_diagnostics(packed):
                pass
        except ValueError as exc:
            raise CardConflictError("运行诊断格式无效：前缀引用不一致") from exc
    raw = json_text(packed).encode("utf-8")
    if len(raw) > _MAX_DECODED:
        # Keep unusually large groups inline rather than truncate or reject a turn.
        return {**metadata, FIELD: packed}, None
    block = DiagnosticBlock(identity, len(raw), _digest(identity, raw), zlib.compress(raw, 1))
    head = {**metadata, REFERENCE: block.digest}
    del head[FIELD]
    return head, block


def read_diagnostic_records(db: sqlite3.Connection, identity: str, head: dict) -> list:
    """Return packed v1/v2 rows from the same read snapshot as the head."""
    if not isinstance(head, dict):
        raise CardConflictError("运行诊断记录格式无效")
    if REFERENCE not in head:
        return _inline_records(head)
    try:
        block = db.execute(
            "SELECT raw_size,payload FROM card_request_diagnostics WHERE integration_id=? "
            "AND codec='zlib-json-v1' AND typeof(raw_size)='integer' AND raw_size BETWEEN 1 AND ? "
            "AND typeof(payload)='blob' AND length(payload)<=?",
            (identity, _MAX_DECODED, _MAX_DECODED + 1024 * 1024),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        # A read-only v9 inspection cannot resolve v10 references. Do not mask I/O or lock failures.
        if str(exc) != "no such table: card_request_diagnostics":
            raise
        raise CardConflictError("运行诊断缺失或引用不一致") from exc
    if not block or FIELD in head:
        raise CardConflictError("运行诊断缺失或引用不一致")
    size, payload = block
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(payload, size + 1)
        if (len(raw) != size or not decoder.eof or decoder.unused_data
                or _digest(identity, raw) != head[REFERENCE]):
            raise ValueError("invalid diagnostic block")
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("invalid diagnostic records")
        return rows
    except (ValueError, zlib.error, TypeError) as exc:
        raise CardConflictError("运行诊断完整性校验失败") from exc
