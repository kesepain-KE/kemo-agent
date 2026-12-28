"""无网络范围限制的 HTTP 请求与网页正文读取工具。"""

from __future__ import annotations

from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
from time import monotonic
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from provider.http_identity import user_agent


_DEFAULT_MAX_BYTES = 2_000_000
_MIN_BYTES_LIMIT = 1_000
_MAX_BYTES_LIMIT = 10_000_000
_READ_STRATEGIES = {"auto", "direct", "reader"}
_READER_SERVICES = {"auto", "jina", "markdown_new", "defuddle"}
_DEFAULT_WEB_READ_CHARS = 20_000
_MAX_WEB_READ_CHARS = 100_000
_READER_URLS = {
    "jina": "https://r.jina.ai/{url}",
    "markdown_new": "https://markdown.new/{url}",
    "defuddle": "https://defuddle.md/{url}",
}
_WHITESPACE = re.compile(r"[ \t]{2,}")


def _result(ok: bool, **fields: Any) -> dict[str, Any]:
    return {"ok": ok, **fields}


def _validate_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url 不能为空")
    value = url.strip()
    parsed = urlsplit(value)
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"仅支持有效的 http/https URL: {url}")
    return value


def _request_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    result = {"User-Agent": user_agent()}
    for name, value in (headers or {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("headers 的键和值必须是字符串")
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            raise ValueError("headers 不得包含换行符")
        result[name] = value
    return result


def _read_limited(
    response: Any,
    max_bytes: int = _DEFAULT_MAX_BYTES,
) -> tuple[bytes, bool]:
    raw = response.read(max_bytes + 1)
    return raw[:max_bytes], len(raw) > max_bytes


def _open(
    url: str,
    *,
    method: str,
    data: bytes | None = None,
    headers: dict[str, Any] | None = None,
    timeout: float,
    max_bytes: int = _DEFAULT_MAX_BYTES,
) -> tuple[int, dict[str, str], bytes, bool, str | None]:
    value = _validate_url(url)
    request = urllib.request.Request(
        value,
        data=data,
        headers=_request_headers(headers),
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw, truncated = _read_limited(response, max_bytes)
            return int(response.status), dict(response.headers), raw, truncated, None
    except urllib.error.HTTPError as exc:
        raw, truncated = _read_limited(exc, max_bytes)
        return int(exc.code), dict(exc.headers or {}), raw, truncated, str(exc.reason)
    except urllib.error.URLError as exc:
        raise ConnectionError(f"连接失败: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ConnectionError(f"请求超时: {exc}") from exc
    except OSError as exc:
        raise ConnectionError(f"网络请求失败: {exc}") from exc


def _header(headers: dict[str, str], name: str) -> str:
    expected = name.casefold()
    return next((value for key, value in headers.items() if key.casefold() == expected), "")


def _decode(raw: bytes, content_type: str) -> str:
    matched = re.search(r"charset=([^;\s]+)", content_type, re.IGNORECASE)
    candidates = [matched.group(1).strip('"\'')] if matched else []
    candidates.extend(("utf-8", "gbk"))
    for encoding in dict.fromkeys(candidates):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _body(raw: bytes, content_type: str) -> Any:
    text = _decode(raw, content_type)
    if "json" in content_type.casefold():
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text


def _run_request(
    url: str,
    *,
    method: str,
    body: str = "",
    headers: dict[str, Any] | None = None,
    timeout: float,
    max_bytes: int = 0,
) -> dict[str, Any]:
    limit = max(
        _MIN_BYTES_LIMIT,
        min(max_bytes or _DEFAULT_MAX_BYTES, _MAX_BYTES_LIMIT),
    )
    data = body.encode("utf-8") if method in {"POST", "PUT", "PATCH"} else None
    try:
        status, response_headers, raw, truncated, reason = _open(
            url,
            method=method,
            data=data,
            headers=headers,
            timeout=timeout,
            max_bytes=limit,
        )
    except ConnectionError as exc:
        return _result(
            False,
            error=str(exc),
            status=0,
            url=url,
            body="",
            content_type="",
            truncated=False,
        )
    content_type = _header(response_headers, "content-type")
    ok = 200 <= status < 400
    result = _result(
        ok,
        status=status,
        url=url,
        body=_body(raw, content_type),
        content_type=content_type,
        truncated=truncated,
    )
    if not ok:
        result["error"] = reason or f"HTTP {status}"
    return result


def _run_get(
    url: str,
    headers: dict[str, Any] | None = None,
    timeout: float = 0,
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    return _run_request(
        url,
        method="GET",
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _run_post(
    url: str,
    body: str = "",
    headers: dict[str, Any] | None = None,
    timeout: float = 0,
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    return _run_request(
        url,
        method="POST",
        body=body,
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _run_put(
    url: str,
    body: str = "",
    headers: dict[str, Any] | None = None,
    timeout: float = 0,
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    return _run_request(
        url,
        method="PUT",
        body=body,
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _run_delete(
    url: str,
    headers: dict[str, Any] | None = None,
    timeout: float = 0,
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    return _run_request(
        url,
        method="DELETE",
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _run_patch(
    url: str,
    body: str = "",
    headers: dict[str, Any] | None = None,
    timeout: float = 0,
    max_bytes: int = 0,
    **_kw: Any,
) -> dict[str, Any]:
    return _run_request(
        url,
        method="PATCH",
        body=body,
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
    )


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head", "nav", "footer", "header", "aside"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head", "nav", "footer", "header", "aside"}:
            self._skip_depth = max(0, self._skip_depth - 1)
        if self._skip_depth == 0 and tag in {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}:
            self.text.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.text.append(data.strip())


def _extract_text(value: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(value)
    lines = []
    for line in " ".join(extractor.text).splitlines():
        normalized = _WHITESPACE.sub(" ", line).strip()
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _read_direct(url: str, max_chars: int, timeout: float) -> tuple[str, bool, str]:
    status, headers, raw, response_truncated, reason = _open(
        url, method="GET", timeout=timeout,
    )
    if not 200 <= status < 400:
        raise ConnectionError(f"HTTP {status}: {reason or '请求失败'}")
    content_type = _header(headers, "content-type")
    decoded = _decode(raw, content_type)
    text = _extract_text(decoded) if "html" in content_type.casefold() or "<html" in decoded[:500].casefold() else decoded.strip()
    if len(text) < 40:
        return "", response_truncated, content_type
    return text[:max_chars], response_truncated or len(text) > max_chars, content_type


def _read_reader(url: str, service: str, max_chars: int, timeout: float) -> tuple[str, bool, str]:
    reader_url = _READER_URLS[service].format(url=url)
    status, headers, raw, response_truncated, reason = _open(
        reader_url, method="GET", timeout=timeout,
    )
    if not 200 <= status < 400:
        raise ConnectionError(f"reader HTTP {status}: {reason or '请求失败'}")
    content_type = _header(headers, "content-type")
    text = _decode(raw, content_type).strip()
    return text[:max_chars], response_truncated or len(text) > max_chars, content_type


def _public_reader_target(url: str) -> bool:
    # Auto mode must not disclose local hosts or credential-bearing URLs to hosted readers.
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.query or parsed.fragment:
        return False
    host = parsed.hostname
    if not host or ("." not in host and ":" not in host):
        return False
    try:
        addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return bool(addresses) and all(
        (ip := ipaddress.ip_address(address[4][0])).is_global and not ip.is_multicast
        for address in addresses
    )


def _run_read(
    url: str,
    strategy: str = "auto",
    reader_service: str = "auto",
    max_chars: int = 0,
    timeout: float = 0,
    **_kw: Any,
) -> dict[str, Any]:
    value = _validate_url(url)
    if strategy not in _READ_STRATEGIES:
        raise ValueError(f"未知 strategy: {strategy}")
    if reader_service not in _READER_SERVICES:
        raise ValueError(f"未知 reader_service: {reader_service}")
    limit = min(max(1000, max_chars or _DEFAULT_WEB_READ_CHARS), _MAX_WEB_READ_CHARS)
    errors: list[str] = []
    deadline = monotonic() + timeout
    if strategy in {"auto", "direct"}:
        try:
            text, truncated, content_type = _read_direct(value, limit, timeout)
            if text:
                return _result(True, url=value, text=text, chars=len(text), source="direct", content_type=content_type, truncated=truncated)
        except OSError as exc:
            errors.append(f"direct: {exc}")
    if strategy in {"auto", "reader"}:
        if monotonic() >= deadline:
            errors.append("网页读取已达总超时")
        elif reader_service == "auto" and not _public_reader_target(value):
            errors.append("自动阅读器只转发可确认的公网地址，且不携带凭据、查询参数或片段；请使用 direct")
        else:
            services = tuple(_READER_URLS) if reader_service == "auto" else (reader_service,)
            for service in services:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    errors.append("网页读取已达总超时")
                    break
                try:
                    text, truncated, content_type = _read_reader(value, service, limit, remaining)
                except OSError as exc:
                    errors.append(f"reader:{service}: {exc}")
                    continue
                if text:
                    return _result(True, url=value, text=text, chars=len(text), source=f"reader:{service}", content_type=content_type, truncated=truncated)
                errors.append(f"reader:{service}: 未返回正文")
    return _result(
        False,
        url=value,
        error="；".join(errors) or "无法获取网页正文",
        text="",
        chars=0,
        source="",
        content_type="",
        truncated=False,
    )


_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _timeout_seconds(timeout_ms: int | None, context: dict[str, Any]) -> float:
    if timeout_ms is not None:
        if type(timeout_ms) is not int or timeout_ms < 1000 or timeout_ms > 3_600_000:
            raise ValueError("timeout_ms 必须是 1000..3600000 的整数毫秒")
        return max(1.0, min(timeout_ms / 1000.0, 3600.0))
    context_timeout = context.get("tool_timeout")
    if context_timeout is None:
        raise ValueError("tool_timeout 未在上下文中提供，请检查配置链路")
    return max(1.0, min(float(context_timeout), 3600.0))


def http_request(
    method: str,
    url: str,
    *,
    context: dict[str, Any],
    headers: dict[str, Any] | None = None,
    body: str = "",
    timeout_ms: int | None = None,
    max_bytes: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    normalized_method = str(method or "").strip().upper()
    if normalized_method not in _HTTP_METHODS:
        raise ValueError("method 必须是 GET/POST/PUT/PATCH/DELETE")
    value = _validate_url(url)
    if normalized_method in {"GET", "DELETE"} and body:
        raise ValueError(f"{normalized_method} 不接受 body")
    timeout = _timeout_seconds(timeout_ms, context)
    limit = max(_MIN_BYTES_LIMIT, min(max_bytes or _DEFAULT_MAX_BYTES, _MAX_BYTES_LIMIT))
    data = body.encode("utf-8") if normalized_method in {"POST", "PUT", "PATCH"} else None
    try:
        status, response_headers, raw, truncated, reason = _open(
            value, method=normalized_method, data=data, headers=headers,
            timeout=timeout, max_bytes=limit,
        )
    except ConnectionError as error:
        return {
            "ok": False,
            "operation": "http_request",
            "method": normalized_method,
            "status": 0,
            "headers": {},
            "body": "",
            "url": value,
            "final_url": value,
            "content_type": "",
            "truncated": False,
            "error": {
                "code": "network_error",
                "message": str(error),
                "retryable": True,
                "repair_action": "check_url_and_network_then_retry",
            },
        }
    content_type = _header(response_headers, "content-type")
    ok = 200 <= status < 400
    result: dict[str, Any] = {
        "ok": ok,
        "operation": "http_request",
        "method": normalized_method,
        "status": status,
        "headers": dict(response_headers),
        "body": _body(raw, content_type),
        "url": value,
        "final_url": value,
        "content_type": content_type,
        "truncated": truncated,
    }
    if not ok:
        result["error"] = {
            "code": "http_status",
            "message": reason or f"HTTP {status}",
            "status_code": status,
            "retryable": status == 429 or status >= 500,
            "repair_action": "inspect_status_before_retry",
        }
    return result


def read_url(
    url: str,
    *,
    context: dict[str, Any],
    format: str = "text",
    strategy: str = "auto",
    reader_service: str = "auto",
    timeout_ms: int | None = None,
    max_chars: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    if format not in {"text", "markdown"}:
        raise ValueError("format 必须是 text 或 markdown")
    timeout = _timeout_seconds(timeout_ms, context)
    result = _run_read(
        url,
        strategy=strategy,
        reader_service=reader_service,
        max_chars=max_chars,
        timeout=timeout,
    )
    value = dict(result)
    value["operation"] = "read_url"
    value["format"] = format
    value["final_url"] = value.get("url") or url
    value["markdown"] = value.get("text", "") if format == "markdown" else None
    if not value.get("ok") and not isinstance(value.get("error"), dict):
        value["error"] = {
            "code": "read_url_failed",
            "message": str(value.get("error") or "无法获取网页正文"),
            "retryable": True,
            "repair_action": "try_direct_or_check_url",
        }
    return value


_ACTIONS = {
    "get": _run_get,
    "post": _run_post,
    "put": _run_put,
    "delete": _run_delete,
    "patch": _run_patch,
    "read": _run_read,
}


def run(action: str, url: str, *, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    handler = _ACTIONS.get(action)
    if handler is None:
        raise ValueError(f"未知 action: {action}，可选: {', '.join(sorted(_ACTIONS))}")
    requested_timeout = kwargs.pop("timeout", 0)
    context_timeout = context.get("tool_timeout")
    if context_timeout is None:
        raise ValueError("tool_timeout 未在上下文中提供，请检查配置链路")
    timeout = float(requested_timeout or context_timeout)
    kwargs["timeout"] = max(1.0, min(timeout, 3600.0))
    return handler(url=_validate_url(url), **kwargs)
