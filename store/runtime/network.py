"""Bounded HTTP downloads with source-scoped private access and pinned DNS."""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import time
from urllib.parse import SplitResult, parse_qsl, urljoin, urlsplit

from .contracts import StoreError

_GITHUB = re.compile(r"/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})/?")
_CREDENTIAL = re.compile(r"token|password|secret|credential|(?:api|access)[_-]?key|signature|authorization|^key$", re.I)
_REDIRECT = {301, 302, 303, 307, 308}
_GITHUB_INDEX = "kemo-index.json"
_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
_TRANSLATION_NETWORKS = tuple(ipaddress.ip_network(value) for value in ("64:ff9b::/96", "64:ff9b:1::/48"))
_IPV6_METADATA = ipaddress.IPv6Address("fd00:ec2::254")
_AUTHORITY_V6 = re.compile(r"\[[0-9a-f:.]+\](?::[0-9]+)?", re.I)
_ADDRESS_ERROR = "仅允许公网地址或已配置来源的显式内网 IP"
_URL_ERROR = "请填写不含凭据的 HTTP 或 HTTPS 地址"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
PrivateOrigin = tuple[str, IPAddress, int]


def _check_url_text(url: str) -> None:
    if (not url or len(url) > 2048 or "\\" in url or "#" in url
            or any(ord(c) <= 32 or 127 <= ord(c) <= 159 for c in url)):
        raise StoreError("invalid_source_url", _URL_ERROR)


def _http_parts(url: str, *, redirect=False) -> SplitResult:
    _check_url_text(url)
    try:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or "%" in parts.hostname
                or parts.username is not None or parts.netloc.endswith(":") or parts.port == 0
                or ("[" in parts.netloc and not _AUTHORITY_V6.fullmatch(parts.netloc))
                or (not redirect and any(_CREDENTIAL.search(k) for k, _ in parse_qsl(parts.query)))):
            raise ValueError()
    except ValueError:
        raise StoreError("invalid_source_url", _URL_ERROR) from None
    return parts


def http_url(url: str, *, redirect=False) -> str:
    _http_parts(url, redirect=redirect)
    return url


def _default_port(parts: SplitResult) -> int:
    return 443 if parts.scheme == "https" else 80


def _port(parts: SplitResult) -> int:
    return parts.port or _default_port(parts)


def _require_default_port(parts: SplitResult) -> None:
    if _port(parts) != _default_port(parts):
        raise StoreError("invalid_source_url", "只有显式内网 IP 来源可以使用自定义端口")


def _literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _private_origin(parts: SplitResult) -> PrivateOrigin | None:
    assert parts.hostname is not None
    address = _literal(parts.hostname)
    if address is not None and address != _IPV6_METADATA and any(address in net for net in _PRIVATE_NETWORKS):
        return parts.scheme, address, _port(parts)
    return None


def reference_url(url: str, index_url: str) -> str:
    """Do not widen ports on external links or automatically loaded card images."""
    parts = _http_parts(url)
    if _port(parts) != _default_port(parts):
        origin = _private_origin(parts)
        if origin is None or origin != _private_origin(_http_parts(index_url)):
            _require_default_port(parts)
    return url


def index_request(url: str) -> tuple[str, str]:
    parts = _http_parts(url)
    if _private_origin(parts) is None:
        _require_default_port(parts)
    if parts.hostname == "github.com":
        match = _GITHUB.fullmatch(parts.path)
        if parts.scheme != "https" or parts.query or not match:
            raise StoreError("invalid_source_url", "GitHub 源须为公开仓库根地址：https://github.com/OWNER/REPO")
        owner, repo = match.groups()
        repo = repo.removesuffix(".git")
        if repo in {"", ".", ".."}:
            raise StoreError("invalid_source_url", "GitHub 仓库名称无效")
        return f"https://api.github.com/repos/{owner}/{repo}/contents/{_GITHUB_INDEX}", "github"
    return url, "index"


def _public(value: IPAddress) -> bool:
    if isinstance(value, ipaddress.IPv6Address):
        if (value.scope_id or value.ipv4_mapped or value.sixtofour or value.teredo
                or any(value in net for net in _TRANSLATION_NETWORKS)):
            return False
    return value.is_global and not (value.is_multicast or value.is_reserved)


def _addresses(parts: SplitResult, private_origin: PrivateOrigin | None) -> tuple[str, ...]:
    host = parts.hostname
    assert host is not None
    if private_origin is not None:
        if _private_origin(parts) != private_origin:
            raise StoreError("source_unavailable", "内网索引和安装包必须使用与已配置来源相同的协议、IP 和端口", 502)
        return (str(private_origin[1]),)

    literal = _literal(host)
    if literal is not None and not _public(literal):
        raise StoreError("source_unavailable", _ADDRESS_ERROR, 502)
    _require_default_port(parts)
    if literal is not None:
        return (str(literal),)
    addresses = tuple(dict.fromkeys(
        str(row[4][0]) for row in socket.getaddrinfo(host, _port(parts), type=socket.SOCK_STREAM)
    ))
    if not addresses or not all(_public(ipaddress.ip_address(ip)) for ip in addresses):
        raise StoreError("source_unavailable", _ADDRESS_ERROR, 502)
    return addresses


def _send(parts, path, addresses, limit, deadline, size_code):
    host = parts.hostname
    secure = parts.scheme == "https"
    port = _port(parts)
    timeout = min(5, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError()
    connection = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
        host, port, timeout=timeout,
    )

    def open_socket(_host_port, timeout, source_address):
        # Keep Host and TLS identity from the URL; only TCP uses checked literals.
        for address in addresses:
            remaining = min(timeout, deadline - time.monotonic())
            if remaining <= 0:
                break
            try:
                return socket.create_connection((address, port), remaining, source_address)
            except OSError:
                continue
        raise ConnectionError()

    setattr(connection, "_create_connection", open_socket)
    try:
        connection.request("GET", path, headers={
            "User-Agent": "Kemo-Agent-Capability-Market",
            "Accept": "application/vnd.github.raw+json" if host == "api.github.com" else "*/*",
            "Accept-Encoding": "identity",
            "Connection": "close",
        })
        with connection.getresponse() as response:
            if response.status in _REDIRECT:
                return response.getheader("Location"), None
            if response.status != 200:
                raise StoreError("source_unavailable", f"来源返回 HTTP {response.status}", 502)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise StoreError("source_unavailable", "来源未返回未编码的原始内容", 502)
            size = response.getheader("Content-Length")
            if size is not None and (not size.isdecimal() or int(size) > limit):
                raise StoreError(size_code, "下载内容超过上限", 413)
            data = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                chunk = response.read1(min(65536, limit - len(data) + 1))
                if not chunk:
                    return None, bytes(data)
                data.extend(chunk)
                if len(data) > limit:
                    raise StoreError(size_code, "下载内容超过上限", 413)
    finally:
        connection.close()


def fetch(url: str, limit: int, *, size_code: str, source_url: str | None = None) -> tuple[bytes, str]:
    # Only the saved index URL can grant private access, never a package URL or redirect.
    private_origin = _private_origin(_http_parts(source_url)) if source_url is not None else None
    deadline = time.monotonic() + 20
    secure = False
    try:
        for i in range(5):
            parts = _http_parts(url, redirect=i > 0 and private_origin is None)
            if secure and parts.scheme != "https":
                break
            secure = parts.scheme == "https"
            addresses = _addresses(parts, private_origin)
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            redirect, data = _send(parts, target, addresses, limit, deadline, size_code)
            if data is not None:
                return data, url
            if not redirect:
                break
            _check_url_text(redirect)
            url = urljoin(url, redirect)
    except (OSError, http.client.HTTPException, UnicodeError, ValueError):
        raise StoreError("source_unavailable", "无法读取来源（连接、证书或超时）", 502) from None
    raise StoreError("source_unavailable", "来源重定向无效、降级或超限", 502)
