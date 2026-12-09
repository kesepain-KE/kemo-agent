"""Exercise the download policy without sending traffic to external targets."""

from __future__ import annotations

import socket

import pytest

from store.runtime import network
from store.runtime.contracts import StoreError


@pytest.fixture
def transport(monkeypatch):
    responses, calls = {}, []

    def resolve(host, port, *, type):
        assert host == "public.example.test"
        return [(0, type, 0, "", ("93.184.215.14", port))]

    def send(parts, path, addresses, _limit, _deadline, _code):
        calls.append((parts.netloc, path, addresses))
        if path in responses:
            return responses[path], None
        return None, b"fixture"

    monkeypatch.setattr(network.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(network, "_send", send)
    return responses, calls


def fetch(url, *, source=None):
    return network.fetch(url, 1024, size_code="index_invalid", source_url=source)


@pytest.mark.parametrize(("origin", "ip"), [
    ("http://10.66.0.20:8099", "10.66.0.20"),
    ("http://172.18.0.3:8099", "172.18.0.3"),
    ("http://192.168.10.20:18099", "192.168.10.20"),
    ("https://[fd00:0::1234]:8443", "fd00::1234"),
])
def test_private_source_authorizes_its_literal_and_port(transport, origin, ip):
    redirects, calls = transport
    source = origin + "/index.json"
    redirects["/index.json"] = origin.replace("fd00:0::", "fd00::") + "/catalog/kemo-index.json"
    url, kind = network.index_request(source)
    assert (url, kind) == (source, "index")
    assert fetch(url, source=source) == (b"fixture", redirects["/index.json"])
    assert [request[1:] for request in calls] == [
        ("/index.json", (ip,)), ("/catalog/kemo-index.json", (ip,)),
    ]


@pytest.mark.parametrize("host", [
    "0.0.0.0", "127.0.0.1", "169.254.169.254", "169.254.0.1", "192.0.2.1",
    "224.0.0.1", "255.255.255.255", "[::]", "[::1]", "[fe80::1]", "[ff02::1]",
    "[::ffff:10.0.0.1]", "[::ffff:8.8.8.8]", "[2002::1]", "[2001::1]",
    "[64:ff9b::1]", "[64:ff9b:1::1]", "[fd00:ec2::254]",
])
def test_source_cannot_authorize_special_addresses(transport, host):
    _, calls = transport
    url = f"http://{host}/index"
    with pytest.raises(StoreError) as exc:
        fetch(url, source=url)
    assert exc.value.code == "source_unavailable"
    assert not calls


@pytest.mark.parametrize("address", ["10.0.0.2", "fd00::1", "::ffff:8.8.8.8"])
def test_any_nonpublic_dns_answer_blocks_the_request(transport, monkeypatch, address):
    _, calls = transport
    monkeypatch.setattr(network.socket, "getaddrinfo", lambda *_a, **_kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.215.14", 80)),
        (0, socket.SOCK_STREAM, 0, "", (address, 80)),
    ])
    url = "http://public.example.test/index"
    with pytest.raises(StoreError) as exc:
        fetch(url, source=url)
    assert exc.value.code == "source_unavailable"
    assert not calls


@pytest.mark.parametrize("url", [
    "http://public.example.test:8080/index", "https://93.184.215.14:8443/index",
    "http://10.0.0.2:0/index", "http://10.0.0.2:65536/index", "http://10.0.0.2:/index",
    "http://[fd00::1%251]:8099/index", "http://name:secret@10.0.0.2/index",
    "http://10.0.0.2/index?api_key=value", "http://public.example.test/index?token=value",
    "http://10.0.0.2/index#", "https://github.com/foo/bar/tree/main",
])
def test_invalid_index_addresses_preserve_validation_at_save(url):
    with pytest.raises(StoreError) as exc:
        network.index_request(url)
    assert exc.value.code == "invalid_source_url"


@pytest.mark.parametrize(("source", "target"), [
    ("https://public.example.test/index", "https://10.0.0.2:8443/index"),
    ("https://public.example.test/index", "http://public.example.test/elsewhere"),
    ("https://10.0.0.2:8443/index", "https://10.0.0.3:8443/index"),
    ("https://10.0.0.2:8443/index", "https://10.0.0.2:8444/index"),
    ("https://10.0.0.2:8443/index", "http://10.0.0.2:8443/index"),
    ("https://10.0.0.2:8443/index", "https://public.example.test/elsewhere"),
    ("https://10.0.0.2:8443/index", "https://10.0.0.2:8443/elsewhere?token=value"),
])
def test_forbidden_redirect_stops_after_first_request(transport, source, target):
    redirects, calls = transport
    redirects["/index"] = target
    with pytest.raises(StoreError) as exc:
        fetch(source, source=source)
    expected = "invalid_source_url" if "?token=" in target else "source_unavailable"
    assert exc.value.code == expected
    assert len(calls) == 1


def test_public_redirect_preserves_signed_https_cdn(transport):
    redirects, calls = transport
    url = "https://public.example.test/index"
    redirects["/index"] = "https://93.184.215.14/asset.zip?signature=fixture"
    assert fetch(url, source=url) == (b"fixture", redirects["/index"])
    assert calls == [
        ("public.example.test", "/index", ("93.184.215.14",)),
        ("93.184.215.14", "/asset.zip?signature=fixture", ("93.184.215.14",)),
    ]


def test_private_access_is_disabled_without_an_explicit_source(transport):
    _, calls = transport
    with pytest.raises(StoreError) as exc:
        fetch("http://10.0.0.2/index")
    assert exc.value.code == "source_unavailable"
    assert not calls
