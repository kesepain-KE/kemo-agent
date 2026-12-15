"""Web authentication configuration and signed-session state helpers."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from web.accounts import Account, load_accounts


_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SESSION_KEY = "kemo_web_auth"
WEB_SESSION_MAX_AGE_SECONDS = 2 * 60 * 60
WEB_PARTIAL_SESSION_MAX_AGE_SECONDS = 5 * 60


class WebAuthConfigError(ValueError):
    pass


def validate_web_bind(host: str, config: "WebAuthConfig") -> None:
    """Instance-admin auth is mandatory when binding beyond loopback."""
    try:
        loopback = ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        loopback = host.casefold() == "localhost"
    if not loopback and not config.enabled:
        raise WebAuthConfigError("非回环 Web 监听必须配置 WEB_ACCESS_TOKEN、WEB_ACCOUNTS_FILE 或 WEB_USERNAME/WEB_PASSWORD")


class WebAuthError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        status: int,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.headers = dict(headers or {})


def _env_nonnegative_int(
    source: Mapping[str, str],
    name: str,
    default: int,
) -> int:
    raw = str(source.get(name, "")).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise WebAuthConfigError(f"{name} 必须是整数") from exc
    if value < 0:
        raise WebAuthConfigError(f"{name} 不能小于 0")
    return value


def _env_positive_int(
    source: Mapping[str, str],
    name: str,
    default: int,
) -> int:
    value = _env_nonnegative_int(source, name, default)
    if value < 1:
        raise WebAuthConfigError(f"{name} 必须大于 0")
    return value


def _env_bool(source: Mapping[str, str], name: str, default: bool) -> bool:
    raw = str(source.get(name, "")).strip().casefold()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise WebAuthConfigError(f"{name} 必须是 true/false")


def _trusted_proxies(value: str) -> tuple[str, ...]:
    entries = tuple(item.strip() for item in str(value).split(",") if item.strip())
    for entry in entries:
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError as exc:
            raise WebAuthConfigError(
                f"WEB_AUTH_TRUSTED_PROXIES 包含无效 IP 或网段：{entry}"
            ) from exc
    return entries


@dataclass(frozen=True, slots=True)
class WebAuthConfig:
    access_token: str = ""
    username: str = ""
    password: str = ""
    session_secret: str = ""
    cookie_name: str = "kemo_agent_session"
    cookie_secure: bool = False
    ip_max_failures: int = 0
    ip_window_seconds: int = 600
    ip_lock_seconds: int = 900
    trusted_proxies: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    max_json_body_bytes: int = 2 * 1024 * 1024
    ip_max_keys: int = 10_000
    accounts: tuple[Account, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        username = self.username.strip()
        cookie_name = self.cookie_name.strip() or "kemo_agent_session"
        session_secret = self.session_secret or secrets.token_hex(32)
        object.__setattr__(self, "username", username)
        object.__setattr__(self, "cookie_name", cookie_name)
        object.__setattr__(self, "session_secret", session_secret)
        object.__setattr__(self, "trusted_proxies", tuple(self.trusted_proxies))
        if self.accounts:
            # Invalidate older signed sessions when accounts or grants change.
            grants = [(a.name, a.profile, a.role, a.verifier) for a in self.accounts]
            key = hmac.new(session_secret.encode(), repr(grants).encode(), hashlib.sha256).hexdigest()
            object.__setattr__(self, "session_secret", key)
            if username or self.password:
                raise WebAuthConfigError("成员模式不与实例用户名密码混用")
            if not self.ip_max_failures:
                object.__setattr__(self, "ip_max_failures", 8)
        if bool(username) != bool(self.password):
            raise WebAuthConfigError("WEB_USERNAME 与 WEB_PASSWORD 必须同时配置或同时留空")
        if not _COOKIE_NAME.fullmatch(cookie_name):
            raise WebAuthConfigError("WEB_SESSION_COOKIE_NAME 不是合法的 Cookie 名称")
        if self.ip_max_failures < 0:
            raise WebAuthConfigError("WEB_AUTH_IP_MAX_FAILURES 不能小于 0")
        if self.ip_window_seconds < 1:
            raise WebAuthConfigError("WEB_AUTH_IP_WINDOW_SECONDS 必须大于 0")
        if self.ip_lock_seconds < 1:
            raise WebAuthConfigError("WEB_AUTH_IP_LOCK_SECONDS 必须大于 0")
        _trusted_proxies(",".join(self.trusted_proxies))
        if self.max_json_body_bytes < 1 or self.ip_max_keys < 1:
            raise WebAuthConfigError("请求大小和限流容量必须为正整数")
        if "*" in self.allowed_hosts:
            if self.allowed_hosts != ("*",):
                raise WebAuthConfigError("WEB_ALLOWED_HOSTS 中的 * 只能单独使用")
            logging.getLogger(__name__).warning("WEB_ALLOWED_HOSTS=*：不限制 Web Host，仍检查来源与认证")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, *, root: Path | None = None) -> "WebAuthConfig":
        source = os.environ if environ is None else environ
        path = source.get("WEB_ACCOUNTS_FILE", "").strip()
        base = root or Path.cwd()
        return cls(
            accounts=load_accounts(base, base / path) if path else (),
            allowed_hosts=tuple(v.strip().lower() for v in source.get("WEB_ALLOWED_HOSTS", "").split(",") if v.strip()),
            allowed_origins=tuple(v.strip() for v in source.get("WEB_ALLOWED_ORIGINS", "").split(",") if v.strip()),
            max_json_body_bytes=_env_positive_int(source, "WEB_MAX_JSON_BODY_BYTES", 2 * 1024 * 1024),
            ip_max_keys=_env_positive_int(source, "WEB_AUTH_IP_MAX_KEYS", 10_000),
            access_token=source.get("WEB_ACCESS_TOKEN", ""),
            username=source.get("WEB_USERNAME", ""),
            password=source.get("WEB_PASSWORD", ""),
            session_secret=source.get("WEB_SESSION_SECRET", ""),
            cookie_name=source.get("WEB_SESSION_COOKIE_NAME", "kemo_agent_session"),
            cookie_secure=_env_bool(source, "WEB_SESSION_COOKIE_SECURE", False),
            ip_max_failures=_env_nonnegative_int(
                source, "WEB_AUTH_IP_MAX_FAILURES", 0
            ),
            ip_window_seconds=_env_positive_int(
                source, "WEB_AUTH_IP_WINDOW_SECONDS", 600
            ),
            ip_lock_seconds=_env_positive_int(
                source, "WEB_AUTH_IP_LOCK_SECONDS", 900
            ),
            trusted_proxies=_trusted_proxies(
                source.get("WEB_AUTH_TRUSTED_PROXIES", "")
            ),
        )

    @property
    def token_enabled(self) -> bool:
        return bool(self.access_token)

    @property
    def password_enabled(self) -> bool:
        return bool(self.accounts or (self.username and self.password))

    @property
    def enabled(self) -> bool:
        return self.token_enabled or self.password_enabled

    @property
    def requires_both(self) -> bool:
        return self.token_enabled and self.password_enabled

    def public_summary(self) -> dict[str, bool]:
        return {
            "enabled": self.enabled,
            "token_enabled": self.token_enabled,
            "password_enabled": self.password_enabled,
            "session_cookie_configured": bool(self.enabled and self.cookie_name),
            "ip_rate_limit_enabled": self.ip_max_failures > 0,
            "unrestricted_host": self.allowed_hosts == ("*",),
        }


def _same_secret(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


class WebAuthenticator:
    def __init__(self, config: WebAuthConfig) -> None:
        self.config = config

    def _state(self, session: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        state = session.get(_SESSION_KEY) if session is not None else None
        return state if isinstance(state, dict) else None

    def account(self, session: Mapping[str, Any] | None) -> Account | None:
        state = self._state(session)
        if not state or not state.get("authenticated"):
            return None
        return next((a for a in self.config.accounts if a.name == state.get("actor")), None)

    def is_authenticated(self, session: Mapping[str, Any] | None = None) -> bool:
        if not self.config.enabled:
            return True
        state = self._state(session)
        if not state or state.get("authenticated") is not True:
            return False
        if self.config.accounts and not self.account(session):
            return False
        if not self.config.accounts and "actor" in state:
            return False
        method = state.get("method")
        if self.config.requires_both:
            return method == "token+password"
        if self.config.token_enabled:
            return method == "token"
        return method == "password"

    def token_stage_verified(self, session: Mapping[str, Any] | None = None) -> bool:
        if not self.config.requires_both:
            return False
        state = self._state(session)
        if not state or state.get("stage") != "password":
            return False
        try:
            expires_at = int(state.get("expires_at") or 0)
        except (TypeError, ValueError):
            return False
        return expires_at > int(time.time())

    def stage(self, session: Mapping[str, Any] | None = None) -> str:
        if not self.config.enabled:
            return "none"
        if self.is_authenticated(session):
            return "authenticated"
        if self.config.requires_both and self.token_stage_verified(session):
            return "password"
        if self.config.token_enabled:
            return "token"
        return "password"

    def status(self, session: Mapping[str, Any] | None = None) -> dict[str, Any]:
        actor = self.account(session) if self.is_authenticated(session) else None
        return {
            "mode": "members" if self.config.accounts else "personal",
            "actor": actor.name if actor else None,
            "role": actor.role if actor else None,
            "profile": actor.profile if actor else None,
            "enabled": self.config.enabled,
            "authenticated": self.is_authenticated(session),
            "methods": {
                "token": self.config.token_enabled,
                "password": self.config.password_enabled,
            },
            "stage": self.stage(session),
            "requires_both": self.config.requires_both,
            "session_cookie_configured": bool(
                self.config.enabled and self.config.cookie_name
            ),
        }

    def authenticate_token(self, token: str) -> None:
        if not self.config.token_enabled:
            raise WebAuthError("auth_method_disabled", "Token 认证未启用", 409)
        if not _same_secret(str(token), self.config.access_token):
            raise WebAuthError("invalid_credentials", "认证信息无效", 401)

    def authenticate_password(self, username: str, password: str) -> Account | None:
        if not self.config.password_enabled:
            raise WebAuthError("auth_method_disabled", "账号密码认证未启用", 409)
        if self.config.accounts:
            account = next((a for a in self.config.accounts if a.name == username), None)
            if not (account or self.config.accounts[0]).accepts(password) or not account:
                raise WebAuthError("invalid_credentials", "认证信息无效", 401)
            return account
        username_ok = _same_secret(str(username), self.config.username)
        password_ok = _same_secret(str(password), self.config.password)
        if not (username_ok and password_ok):
            raise WebAuthError("invalid_credentials", "认证信息无效", 401)

    @staticmethod
    def establish(session: MutableMapping[str, Any], method: str, actor: Account | None = None) -> None:
        session.clear()
        session[_SESSION_KEY] = {
            "authenticated": True,
            **({"actor": actor.name} if actor else {}),
            "method": method,
            "issued_at": int(time.time()),
        }

    @staticmethod
    def establish_token_stage(session: MutableMapping[str, Any]) -> None:
        now = int(time.time())
        session.clear()
        session[_SESSION_KEY] = {
            "authenticated": False,
            "stage": "password",
            "issued_at": now,
            "expires_at": now + WEB_PARTIAL_SESSION_MAX_AGE_SECONDS,
        }

    @staticmethod
    def logout(session: MutableMapping[str, Any]) -> None:
        session.clear()


class AuthFailureLimiter:
    """Thread-safe, in-memory failed-authentication limiter keyed by IP and stage."""

    def __init__(self, config: WebAuthConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], list[float]] = {}
        self._locked_until: dict[tuple[str, str], float] = {}
        self._next_sweep = 0.0

    @property
    def enabled(self) -> bool:
        return self.config.ip_max_failures > 0

    def _trim_locked(self, key: tuple[str, str], now: float) -> None:
        cutoff = now - self.config.ip_window_seconds
        failures = [value for value in self._failures.get(key, ()) if value >= cutoff]
        if failures:
            self._failures[key] = failures
        else:
            self._failures.pop(key, None)
        if self._locked_until.get(key, 0) <= now:
            self._locked_until.pop(key, None)

    def _admit(self, key: tuple[str, str], now: float) -> None:
        self._trim_locked(key, now)
        if self._locked_until.get(key, 0) > now:
            self._raise_locked(self._locked_until[key] - now)
        if key in self._failures:
            return
        if now >= self._next_sweep:
            for old in self._failures.keys() | self._locked_until.keys():
                self._trim_locked(old, now)
            self._next_sweep = now + min(30, self.config.ip_window_seconds, self.config.ip_lock_seconds)
        if len(self._failures) + len(self._locked_until) >= self.config.ip_max_keys:
            raise WebAuthError("auth_limiter_saturated", "认证请求过多，请稍后再试", 429,
                               headers={"Retry-After": str(max(1, math.ceil(self._next_sweep - now)))})

    def _raise_locked(self, retry_after: float) -> None:
        seconds = max(1, math.ceil(retry_after))
        raise WebAuthError(
            "auth_rate_limited",
            "认证失败次数过多，请稍后再试",
            429,
            headers={"Retry-After": str(seconds)},
        )

    def check(self, client_ip: str, stage: str) -> None:
        if not self.enabled:
            return
        key = (client_ip, stage)
        now = time.monotonic()
        with self._lock:
            self._admit(key, now)

    def failure(self, client_ip: str, stage: str) -> None:
        if not self.enabled:
            return
        key = (client_ip, stage)
        now = time.monotonic()
        with self._lock:
            self._admit(key, now)
            failures = self._failures.setdefault(key, [])
            failures.append(now)
            if len(failures) >= self.config.ip_max_failures:
                locked_until = now + self.config.ip_lock_seconds
                self._failures.pop(key)
                self._locked_until[key] = locked_until
                self._raise_locked(self.config.ip_lock_seconds)

    def success(self, client_ip: str, stage: str) -> None:
        if not self.enabled:
            return
        key = (client_ip, stage)
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def clear_ip(self, client_ip: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            for key in [item for item in self._failures if item[0] == client_ip]:
                self._failures.pop(key, None)
            for key in [item for item in self._locked_until if item[0] == client_ip]:
                self._locked_until.pop(key, None)


def resolve_client_ip(
    peer: str,
    forwarded_for: str,
    trusted_proxies: tuple[str, ...],
) -> str:
    """Use X-Forwarded-For only when the direct peer is explicitly trusted."""

    fallback = str(peer or "unknown").strip() or "unknown"
    try:
        peer_address = ipaddress.ip_address(fallback)
    except ValueError:
        return fallback
    networks = tuple(ipaddress.ip_network(item, strict=False) for item in trusted_proxies)
    if not networks or not any(peer_address in network for network in networks):
        return str(peer_address)
    forwarded = [item.strip() for item in str(forwarded_for).split(",") if item.strip()]
    try:
        chain = [ipaddress.ip_address(item) for item in forwarded]
    except ValueError:
        return str(peer_address)
    for address in reversed(chain):
        if any(address in network for network in networks):
            continue
        return str(address)
    return str(chain[0]) if chain else str(peer_address)


def local_unauthenticated_request(
    peer: str | None, headers: Mapping[str, str], trusted_proxies: tuple[str, ...],
) -> bool:
    """No-auth is direct loopback only, or a strictly verified local proxy hop.

    Forwarded-only deployments must enable authentication: guessing that
    header's many address forms is not a reason to weaken this safety gate.
    Uvicorn may already have rewritten the peer; a remote effective peer is
    always rejected, and proxy headers never turn it back into loopback.
    """
    try:
        address = ipaddress.ip_address(str(peer or ""))
    except ValueError:
        return False
    if not address.is_loopback:
        return False
    proxy_headers = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host", "x-forwarded-proto", "via")
    if not any(name in headers for name in proxy_headers):
        return True
    if "forwarded" in headers or not trusted_proxies:
        return False
    networks = tuple(ipaddress.ip_network(item, strict=False) for item in trusted_proxies)
    if not any(address in network for network in networks):
        return False
    forwarded = headers.get("x-forwarded-for")
    real = headers.get("x-real-ip")
    try:
        if forwarded is not None:
            if len(forwarded) > 4096:
                return False
            chain = forwarded.split(",")
            if not 1 <= len(chain) <= 32 or any(not item.strip() for item in chain):
                return False
            for item in chain:
                ipaddress.ip_address(item.strip())
            effective = ipaddress.ip_address(resolve_client_ip(str(address), forwarded, trusted_proxies))
        elif real is not None:
            effective = ipaddress.ip_address(real.strip())
        else:
            return False
        if real is not None and ipaddress.ip_address(real.strip()) != effective:
            return False
    except ValueError:
        return False
    return effective.is_loopback
