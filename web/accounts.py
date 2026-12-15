"""Explicit Web accounts, separate from mutable user profiles."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from run.config import ConfigError, list_users, read_yaml_object


@dataclass(frozen=True, slots=True)
class Account:
    name: str
    role: Literal["owner", "member"]
    profile: str
    verifier: str = field(repr=False)

    def accepts(self, password: str) -> bool:
        salt, _ = self.verifier.split(":")
        return hmac.compare_digest(password_hash(password, bytes.fromhex(salt)), self.verifier)


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)
    return f"{salt.hex()}:{digest.hex()}"


def load_accounts(root: Path, path: Path) -> tuple[Account, ...]:
    try:
        records = read_yaml_object(path)
    except (ConfigError, OSError, UnicodeError) as exc:
        raise ValueError("无法读取 Web 账号配置，请检查文件与 YAML 格式") from exc
    profiles = set(list_users(root))
    accounts = []
    for name, row in records.items():
        if not isinstance(name, str) or not name or name != name.strip() or not isinstance(row, dict):
            raise ValueError("Web 账号名或配置格式无效")
        if set(row) != {"role", "profile", "password_hash"} or row["role"] not in ("owner", "member"):
            raise ValueError("Web 账号需要 role、profile 和 password_hash")
        profile, verifier = row["profile"], row["password_hash"]
        if not isinstance(profile, str) or profile not in profiles or profile != profile.strip():
            raise ValueError("Web 账号必须绑定已存在的档案")
        if not isinstance(verifier, str) or not re.fullmatch("[0-9a-f]{32}:[0-9a-f]{128}", verifier):
            raise ValueError("Web 账号密码摘要格式无效")
        accounts.append(Account(name, row["role"], profile, verifier))
    if not any(a.role == "owner" for a in accounts):
        raise ValueError("成员模式必须显式指定至少一位主人")
    if len({a.profile.casefold() for a in accounts}) != len(accounts):
        raise ValueError("不同 Web 账号不能绑定同一个默认档案")
    return tuple(accounts)


if __name__ == "__main__":
    from getpass import getpass
    password = getpass("新密码：")
    if len(password) < 12 or password != getpass("确认密码："):
        raise SystemExit("密码至少 12 位且两次输入必须一致")
    print(password_hash(password))
