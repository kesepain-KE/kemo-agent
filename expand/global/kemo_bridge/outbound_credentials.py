"""Credentials issued to this instance by other bridges."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import yaml

from bridge_config import normalize_public_url
from peer_store import BridgeError

VAULT_NAME = "_workspace_credentials.yaml"
OWNER = "kesepain"
_FIELDS = ("url", "peer_id", "label", "secret")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{0,512}")
_TARGET_ID = re.compile(r"[a-f0-9]{32}")


@dataclass(frozen=True)
class OutboundTarget:
    url: str
    peer_id: str
    label: str
    secret: str = field(repr=False)
    allowed_users: tuple[str, ...]
    instance_uuid: str | None = None
    stored_id: str | None = None

    @property
    def target_id(self) -> str:
        identity = self.instance_uuid or self.url
        return self.stored_id or hashlib.sha256(f"{identity}\n{self.peer_id}".encode()).hexdigest()[:32]

    def public(self) -> dict:
        result = {"target_id": self.target_id, "label": self.label, "url": self.url}
        if self.instance_uuid is not None:
            result["instance_uuid"] = self.instance_uuid
        return result


def _target(row: object) -> OutboundTarget:
    if not isinstance(row, dict) or any(not isinstance(row.get(key), str) for key in _FIELDS):
        raise ValueError
    # Accept operator-owned private addresses and reverse-proxy path prefixes.
    url = normalize_public_url(row["url"])
    if not url or len(url) > 2048 or "?" in url or "#" in url or not _TOKEN.fullmatch(row["secret"]):
        raise ValueError
    peer_id = str(UUID(row["peer_id"]))
    instance_uuid = stored_id = None
    if "instance_uuid" in row:
        if not isinstance(row["instance_uuid"], str):
            raise ValueError
        instance_uuid = str(UUID(row["instance_uuid"]))
        if instance_uuid == peer_id:
            raise ValueError
    if "target_id" in row:
        stored_id = row["target_id"]
        if not instance_uuid or not isinstance(stored_id, str) or not _TARGET_ID.fullmatch(stored_id):
            raise ValueError
    users = row.get("allowed_users", [OWNER])
    if not isinstance(users, list) or len(users) > 64 or any(
        not isinstance(user, str) or not 1 <= len(user) <= 128 or user != user.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in user)
        for user in users
    ) or len(set(users)) != len(users):
        raise ValueError
    return OutboundTarget(url, peer_id, row["label"], row["secret"], tuple(users), instance_uuid, stored_id)


def _read(path: Path) -> tuple[dict, list[OutboundTarget]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        rows = data.get("outbound", []) if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError
        targets = [_target(row) for row in rows]
        paired = [(target.peer_id, target.instance_uuid) for target in targets if target.instance_uuid]
        if len({target.target_id for target in targets}) != len(targets) or len(set(paired)) != len(paired):
            raise ValueError
        return data, targets
    except FileNotFoundError:
        return {}, []
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        raise BridgeError(503, "workspace_credentials_unavailable") from None


def list_outbound(path: Path) -> list[dict]:
    return [target.public() for target in _read(path)[1]]


def copy_outbound_key(path: Path, target_id: object) -> str:
    for target in _read(path)[1]:
        if target.target_id == target_id:
            return target.secret
    raise BridgeError(404, "outbound_credential_not_found")


def allowed_targets(path: Path, username: str) -> list[OutboundTarget]:
    return [target for target in _read(path)[1] if username in target.allowed_users]


def import_credential(path: Path, data: dict, *, local_uuid: str) -> dict:
    if "peer_id" in data:
        raise BridgeError(400, "invalid_outbound_credential")
    row = {"url": data.get("url"), "peer_id": local_uuid, "instance_uuid": data.get("instance_uuid"),
           "label": data.get("label", ""), "secret": data.get("secret", "")}
    try:
        target = _target(row)
    except ValueError:
        raise BridgeError(400, "invalid_outbound_credential") from None
    vault, targets = _read(path)
    rows = vault.setdefault("outbound", [])
    paired = next((i for i, old in enumerate(targets)
                   if (old.peer_id, old.instance_uuid) == (local_uuid, target.instance_uuid)), None)
    selected = data.get("target_id")
    if selected is None:
        i = paired
    else:
        i = next((i for i, old in enumerate(targets) if old.target_id == selected), None)
        if i is None:
            raise BridgeError(404, "outbound_credential_not_found")
        old = targets[i]
        if (old.peer_id != local_uuid or old.instance_uuid not in (None, target.instance_uuid)
                or paired not in (None, i)):
            raise BridgeError(409, "outbound_identity_conflict")

    row.update(url=target.url, instance_uuid=target.instance_uuid)
    if i is not None:
        old = targets[i]
        row.update(target_id=old.target_id, secret=target.secret or old.secret)
        if "allowed_users" in rows[i]:
            row["allowed_users"] = rows[i]["allowed_users"]
    if "allowed_users" in data:
        row["allowed_users"] = data["allowed_users"]
    try:
        target = _target(row)
        if not target.secret:
            raise ValueError
    except ValueError:
        raise BridgeError(400, "invalid_outbound_credential") from None
    if i is None:
        rows.append(row)
    else:
        rows[i] = row
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            tmp = Path(handle.name)
            os.chmod(tmp, 0o600)
            yaml.safe_dump(vault, handle, allow_unicode=True, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except (OSError, yaml.YAMLError):
        raise BridgeError(503, "workspace_credentials_unavailable") from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return {"ok": True, **target.public()}
