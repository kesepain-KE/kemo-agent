"""Reject recognizable credentials before ordinary conversation text is accepted."""
from __future__ import annotations

import re

from run.infra import EngineError


class CredentialInputError(EngineError):
    code = "credential_in_chat"


_CREDENTIAL = re.compile(
    r"(?<![a-zA-Z0-9_])(?:sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[a-zA-Z0-9]{20,}|github_pat_[a-zA-Z0-9_]{30,}"
    r"|AKIA[A-Z0-9]{16}|AIza[a-zA-Z0-9_-]{35}|xox[baprs]-[a-zA-Z0-9-]{15,})"
    r"|-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----\s+[A-Za-z0-9+/=]{32,}"
    r"|(?i:\bbearer[ \t]+[a-z0-9._~+/-]{20,})"
    r"|(?i:(?:\b(?:api[_-]?key|access[_-]?token|password|secret|token)\b|密钥|密码)"
    r"[\"']?[ \t]*[:=：][ \t]*[\"']?[a-z0-9_./+!@#$%&*~-]{16,})"
)


def check_conversation_text(text: str) -> None:
    if _CREDENTIAL.search(text):
        raise CredentialInputError("消息可能含有凭据，请移除后重试。密钥请通过专用配置入口填写。")
