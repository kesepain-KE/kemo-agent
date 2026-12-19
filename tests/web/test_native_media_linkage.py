from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
from pathlib import Path

import httpx
import pytest

from events import RunEvent
from provider.schema import ChatResponse, ToolCall
from run.engine import iter_request_events
from run.extensions.media_input_metadata import public_media_assets
from tests.media_input_support import PNG, MediaProvider, make_root, native_blocks
from web.app import create_app
from web.service import WebRunService
from web.services.native_media import media_inputs


@pytest.mark.parametrize("external", [False, True])
def test_native_media_stream_and_history_preserve_status_and_location(tmp_path, external):
    root = tmp_path / "kemo"
    _, image = make_root(root)
    if external:
        image = tmp_path / "outside.png"
        image.write_bytes(PNG)
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[ToolCall(id="attach-one", name="attach_media", arguments={"paths": [str(image)]})]),
        ChatResponse(text="image received"),
    ])
    events = list(iter_request_events(
        {"user": "alice", "source": "web", "session_id": "native-link", "prompt": "inspect"},
        root=root, provider_factory=lambda _: provider,
    ))
    assert not native_blocks(provider.requests[0])
    assert [block.type for block in native_blocks(provider.requests[1])] == ["image"]
    updates = [event.metadata["media_inputs"] for event in events if event.type == "media_input_update"]
    assert [items[0]["status"] for items in updates] == ["prepared", "included"]
    for items in updates:
        assert items[0]["scope"] == ("external" if external else "download")
        assert items[0]["relative_path"] == ("" if external else "screen.png")
        assert items[0]["available"] is True
        assert "path" not in items[0]
        assert RunEvent.from_dict({"type": "media_input_update", "metadata": {"media_inputs": items}}).type == "media_input_update"
    done = next(event for event in events if event.type == "done")
    assert done.metadata["media_inputs"][0]["status"] == "included"
    history = WebRunService(root).history("alice", "native-link")
    history_tool = history["integration_traces"][0]["tools"][0]
    returned = history_tool["media_inputs"][0]
    assert returned["status"] == "included" and returned["tool_call_id"] == history_tool["call_id"]
    assert returned["scope"] == ("external" if external else "download")
    assert returned["available"] is True
    assert "path" not in returned
    assert str(tmp_path) not in json.dumps(returned)

    if external:
        assert history["integrations"][0]["media_inputs"][0]["available"] is True
        app = create_app(service=WebRunService(root))

        async def exercise():
            endpoint = f"/api/users/alice/native-media/{returned['asset_id']}/preview"
            params = {"session_id": "native-link", "call_id": returned["tool_call_id"]}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                response = await client.get(endpoint, params=params)
                assert response.status_code == 200, response.text[:200]
                assert response.content == PNG and response.headers["content-type"] == "image/png"
                assert "inline" in response.headers["content-disposition"]
                assert (await client.get(endpoint, params=params, headers={"Range": "bytes=0-3"})).content == PNG[:4]
                download = await client.get(endpoint, params={**params, "download": True})
                assert download.content == PNG and "attachment" in download.headers["content-disposition"]
                for override in ({"session_id": "different"}, {"call_id": "unknown"}):
                    assert (await client.get(endpoint, params={**params, **override})).status_code == 404
                wrong = endpoint.replace(returned["asset_id"], "asset_other")
                assert (await client.get(wrong, params={**params, "path": str(image)})).status_code == 404
                image.write_bytes(PNG[:-1] + bytes([PNG[-1] ^ 1]))
                assert (await client.get(endpoint, params=params)).status_code == 404
                image.rename(image.with_suffix(".moved"))
                assert (await client.get(endpoint, params=params)).status_code == 404

        asyncio.run(exercise())
        assert len(provider.requests) == 2
        missing = WebRunService(root).history("alice", "native-link")
        assert missing["integration_traces"][0]["tools"][0]["media_inputs"][0]["available"] is False


def test_external_receipt_matches_same_names_and_session_scoped_reuse(tmp_path):
    from run.extensions import describe_local_asset, retain_media_descriptors

    root = tmp_path / "kemo"
    make_root(root)
    paths = [tmp_path / "first" / "preview.png", tmp_path / "second" / "preview.png"]
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(PNG)
    descriptor = describe_local_asset(root, "alice", {"path": str(paths[1])})
    legacy = {**descriptor, "scope": "external", "available": False}
    legacy.pop("path")
    args = [str(path) for path in paths]
    assert media_inputs(root, "alice", [legacy], paths=args)[0]["available"]
    assert not media_inputs(root, "alice", [legacy], paths=args[:1])[0]["available"]
    retain_media_descriptors(root, "alice", [descriptor], source="web", session_id="here", ttl_seconds=3600)
    assert media_inputs(root, "alice", [legacy], retained_session="here")[0]["available"]
    assert not media_inputs(root, "alice", [legacy], retained_session="elsewhere")[0]["available"]


def test_native_media_history_projection_retains_256_entries(tmp_path):
    assets = [
        {"asset_id": f"asset_{i}", "name": f"frame-{i}.png", "status": "included"}
        for i in range(257)
    ]
    expected = [f"asset_{i}" for i in range(256)]
    public = public_media_assets(assets, root=tmp_path, user="alice")
    assert [item["asset_id"] for item in public] == expected
    restored = media_inputs(tmp_path, "alice", assets, final=True)
    assert [item["asset_id"] for item in restored] == expected
    assert restored[-1]["status"] == "included"


def test_projection_never_grants_private_foreign_or_traversing_paths(tmp_path):
    _, image = make_root(tmp_path)
    base = {"asset_id": "asset_test", "name": "screen.png", "media_kind": "image", "size": len(PNG)}
    for path in [tmp_path / "private.png", tmp_path / "users/bob/download/screen.png"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PNG)
        public = public_media_assets([{**base, "path": str(path)}], root=tmp_path, user="alice")[0]
        assert public["scope"] == "external" and public["available"] is False
        assert public["relative_path"] == "" and "path" not in public
    invalid = public_media_assets([{**base, "scope": "download", "relative_path": "../user_config.yaml"}], root=tmp_path, user="alice")[0]
    assert invalid["scope"] == "external"
    missing = media_inputs(tmp_path, "alice", [{**base, "path": str(image.with_name("missing.png")), "status": "failed"}])[0]
    assert missing["available"] is False and missing["status"] == "failed"
    malformed = media_inputs(tmp_path, "alice", [{**base, "scope": [], "status": []}])[0]
    assert malformed["scope"] == "external" and malformed["status"] == "queued"


def test_download_thumbnail_is_scoped_checks_content_and_retains_only_small_preview(tmp_path):
    _, image = make_root(tmp_path)
    service = WebRunService(tmp_path)
    checksum = hashlib.sha256(PNG).hexdigest()
    app = create_app(service=service)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            endpoint = f"/api/users/alice/attachment-thumbnails/{checksum}"
            assert (await client.get(endpoint, params={"path": image.name})).status_code == 404
            assert (await client.get(endpoint, params={"area": "download", "path": image.name})).status_code == 200
            assert (await client.get(endpoint, params={"area": "../bob", "path": image.name})).status_code == 400
            wrong = await client.get("/api/users/alice/attachment-thumbnails/" + "f" * 64, params={"area": "download", "path": image.name})
            assert wrong.status_code == 404
    asyncio.run(exercise())
    assert [path.name for path in image.parent.iterdir()] == ["screen.png"]
    assert (tmp_path / f"users/alice/history/thumbnails/{checksum}.webp").is_file()


def test_hardlinked_or_changed_assets_remain_unavailable(tmp_path):
    _, image = make_root(tmp_path)
    base = {"asset_id": "asset_test", "name": image.name, "media_kind": "image", "size": len(PNG), "path": str(image)}
    linked = image.with_name("hardlink.png")
    os.link(image, linked)
    assert public_media_assets([base], root=tmp_path, user="alice")[0]["available"] is False
    changed = {**base, "size": len(PNG) + 1}
    assert public_media_assets([changed], root=tmp_path, user="alice")[0]["available"] is False
    from web.errors import NotFoundError
    with pytest.raises(NotFoundError):
        WebRunService(tmp_path).attachment_thumbnail(
            "alice", hashlib.sha256(PNG).hexdigest(), path=image.name, area="download",
        )


def test_cancelled_run_retains_queued_audit_but_does_not_claim_delivery(tmp_path):
    _, image = make_root(tmp_path)
    cancel = threading.Event()
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[ToolCall(id="attach-one", name="attach_media", arguments={"paths": [str(image)]})]),
        ChatResponse(text="must not be requested"),
    ])
    events = []
    for event in iter_request_events(
        {"user": "alice", "source": "web", "session_id": "cancel-native", "prompt": "inspect"},
        root=tmp_path, provider_factory=lambda _: provider, cancel_event=cancel,
    ):
        events.append(event)
        if (event.type == "tool_call_result"
                and (event.result or {}).get("result", {}).get("status") == "queued"):
            cancel.set()
    assert len(provider.requests) == 1
    done = next(event for event in events if event.type == "done")
    assert done.metadata["media_inputs"][0]["status"] == "queued"
    history = WebRunService(tmp_path).history("alice", "cancel-native")
    assert history["integration_traces"][0]["tools"][0]["media_inputs"][0]["status"] == "not_sent"


def test_linked_download_directory_is_not_projected_or_used_for_thumbnails(tmp_path):
    _, image = make_root(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    (external / image.name).write_bytes(PNG)
    link = image.parent / "linked"
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    raw = {"asset_id": "asset_test", "name": image.name, "media_kind": "image", "size": len(PNG), "path": str(link / image.name)}
    assert public_media_assets([raw], root=tmp_path, user="alice")[0]["scope"] == "external"
    from web.errors import InvalidRequestError
    with pytest.raises(InvalidRequestError):
        WebRunService(tmp_path).attachment_thumbnail(
            "alice", hashlib.sha256(PNG).hexdigest(), path=f"linked/{image.name}", area="download",
        )


def test_changed_media_publishes_failed_terminal_audit_without_sending(tmp_path):
    _, image = make_root(tmp_path)
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[ToolCall(id="attach-one", name="attach_media", arguments={"paths": [str(image)]})]),
    ])
    events = []
    for event in iter_request_events(
        {"user": "alice", "source": "web", "session_id": "changed-native", "prompt": "inspect"},
        root=tmp_path, provider_factory=lambda _: provider,
    ):
        events.append(event)
        if (event.type == "tool_call_result"
                and (event.result or {}).get("result", {}).get("status") == "queued"):
            image.write_bytes(b"invalid media after queue")
    assert len(provider.requests) == 1
    terminal = next(event for event in events if event.type == "error" and event.metadata.get("committed") is True)
    assert terminal.metadata["media_inputs"][0]["status"] == "failed"
    returned = WebRunService(tmp_path).history("alice", "changed-native")
    assert returned["integration_traces"][0]["tools"][0]["media_inputs"][0]["status"] == "failed"


def _attach(root, *arguments):
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[
            ToolCall(id=f"attach-{list(args)[0]}-{idx}", name="attach_media", arguments=args)
            for idx, args in enumerate(arguments)
        ]),
        ChatResponse(text="done"),
    ])
    events = list(iter_request_events(
        {"user": "alice", "source": "web", "session_id": "preview", "prompt": "inspect"},
        root=root, provider_factory=lambda _: provider,
    ))
    assert len(native_blocks(provider.requests[1])) == 1
    return [event.result["result"]["assets"][0] for event in events
            if event.type == "tool_call_result" and (event.result or {}).get("result", {}).get("assets")]


def _client(root):
    app = create_app(service=WebRunService(root))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def _preview(client, item, **kwargs):
    return await client.get(f"/api/users/alice/native-media/{item['asset_id']}/preview",
                            params={"session_id": "preview", "call_id": item["tool_call_id"]}, **kwargs)


def test_same_bytes_keep_both_originals_but_send_one_block(tmp_path):
    root = tmp_path / "kemo"
    make_root(root)
    paths = [tmp_path / name for name in ("report-A.png", "report-B.png")]
    for path in paths:
        path.write_bytes(PNG)
    receipts = _attach(root, *({"paths": [str(path)]} for path in paths))
    assert {item["name"] for item in receipts} == {path.name for path in paths}
    tools = WebRunService(root).history("alice", "preview")["integration_traces"][0]["tools"]
    items = {tool["media_inputs"][0]["name"]: tool["media_inputs"][0] for tool in tools}
    assert len(items) == 2

    async def exercise():
        async with _client(root) as client:
            for path in paths:
                item = items[path.name]
                assert item["available"] and item["status"] == "included"
                response = await _preview(client, item)
                assert response.content == PNG, (item, response.text[:200])
            paths[0].rename(paths[0].with_suffix(".moved"))
            assert (await _preview(client, items[paths[0].name])).status_code == 404
            assert (await _preview(client, items[paths[1].name])).content == PNG
    asyncio.run(exercise())


def test_history_reuse_outlives_model_cache_not_withdrawal(tmp_path, monkeypatch):
    from run.extensions import media_asset_cache
    from run.history import withdraw_last_integration

    root = tmp_path / "kemo"
    make_root(root)
    image = tmp_path / "test.png"
    image.write_bytes(PNG)
    asset_id = _attach(root, {"paths": [str(image)]})[0]["asset_id"]
    _attach(root, {"asset_ids": [asset_id]})
    later = media_asset_cache.time() + 86400
    monkeypatch.setattr(media_asset_cache, "time", lambda: later)
    assert not media_asset_cache.resolve_retained_media(
        root, "alice", [asset_id], source="web", session_id="preview")[1]
    page = WebRunService(root).history("alice", "preview", limit=3)
    metric = page["integrations"][-1]
    item = page["integration_traces"][-1]["tools"][-1]["media_inputs"][0]
    assert item["available"] and metric["media_inputs"][0]["available"]

    async def exercise():
        async with _client(root) as client:
            assert (await _preview(client, item)).content == PNG
            withdraw_last_integration(root, "alice", "web", "preview",
                                      expected_integration_id=metric["integration_id"],
                                      expected_integration_count=2, expected_prompt="inspect")
            assert (await _preview(client, item)).status_code == 404
    asyncio.run(exercise())


@pytest.mark.parametrize("download", [False, True])
def test_new_revision_between_response_and_send_never_replaces_verified_bytes(tmp_path, monkeypatch, download):
    from starlette.responses import FileResponse

    root = tmp_path / "kemo"
    make_root(root)
    image = tmp_path / "image.png"
    image.write_bytes(PNG)
    _attach(root, {"paths": [str(image)]})
    item = WebRunService(root).history("alice", "preview")["integrations"][0]["media_inputs"][0]
    send_response = FileResponse.__call__

    async def save_before_send(response, scope, receive, send):
        image.write_bytes(PNG + b"new revision")
        await send_response(response, scope, receive, send)

    monkeypatch.setattr(FileResponse, "__call__", save_before_send)

    async def exercise():
        async with _client(root) as client:
            response = await client.get(f"/api/users/alice/native-media/{item['asset_id']}/preview",
                                        params={"session_id": "preview", "call_id": item["tool_call_id"],
                                                "download": download})
            assert response.status_code == 200 and response.content == PNG
            assert (await _preview(client, item)).status_code == 404
    asyncio.run(exercise())


def test_range_reuses_verified_snapshot_and_rechecks_original(tmp_path, monkeypatch):
    root = tmp_path / "kemo"
    make_root(root)
    image = tmp_path / "ranges.png"
    image.write_bytes(PNG)
    _attach(root, {"paths": [str(image)]})
    item = WebRunService(root).history("alice", "preview")["integrations"][0]["media_inputs"][0]
    original_open = Path.open
    reads = []

    def count_reads(path, *args, **kwargs):
        if path == image and "rb" in args:
            reads.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_reads)

    async def exercise():
        async with _client(root) as client:
            for index in range(3):
                part = await _preview(client, item, headers={"Range": f"bytes={index}-{index}"})
                assert part.status_code == 206 and part.content == PNG[index:index+1]
            assert len(reads) == 1
            assert (await _preview(client, item, headers={"Range": "bytes=9999-"})).status_code == 416
            image.write_bytes(PNG[:-1] + bytes([PNG[-1] ^ 1]))
            assert (await _preview(client, item)).status_code == 404
    asyncio.run(exercise())


def test_old_shared_receipt_still_resolves_canonical_source(tmp_path, monkeypatch):
    from run.extensions.media_input_queue import MediaInputQueue

    root = tmp_path / "kemo"
    make_root(root)
    paths = [tmp_path / name for name in ("A.png", "B.png")]
    for image in paths:
        image.write_bytes(PNG)
    original = MediaInputQueue.enqueue

    def old_enqueue(queue, arguments, **kwargs):
        # Old receipts retained a single original, independently of call order.
        return original(queue, {"paths": [str(paths[0])]}, **kwargs)

    monkeypatch.setattr(MediaInputQueue, "enqueue", old_enqueue)
    receipts = _attach(root, *({"paths": [str(path)]} for path in paths))
    assert len(receipts) == 2 and receipts[0]["asset_id"] == receipts[1]["asset_id"]
    tools = WebRunService(root).history("alice", "preview")["integration_traces"][0]["tools"]

    async def exercise():
        async with _client(root) as client:
            assert len(tools) == 2
            for tool in tools:
                item = tool["media_inputs"][0]
                assert item["available"] and item["tool_call_id"] == tool["call_id"]
                assert item["status"] == "included" and (await _preview(client, item)).content == PNG
    asyncio.run(exercise())


@pytest.mark.parametrize(("suffix", "data", "mime"), [
    (".mkv", bytes.fromhex("1a45dfa3") + bytes(12), "video/x-matroska"),
    (".avi", b"RIFF" + bytes(4) + b"AVI " + bytes(4), "video/x-msvideo"),
    (".png", PNG, "image/png"),
], ids=["mkv", "avi", "large-png"])
def test_native_preview_uses_input_formats_and_limits(tmp_path, suffix, data, mime):
    root = tmp_path / "kemo"
    make_root(root, provider_type="kemo")
    image = tmp_path / ("external" + suffix)
    if suffix == ".png":
        data += bytes(10 * 1024 * 1024)
    image.write_bytes(data)
    _attach(root, {"paths": [str(image)]})
    item = WebRunService(root).history("alice", "preview")["integrations"][0]["media_inputs"][0]

    async def exercise():
        async with _client(root) as client:
            response = await _preview(client, item, headers={"Range": "bytes=0-3"})
            assert response.status_code == 206 and response.content == data[:4]
            assert response.headers["content-type"] == mime
    asyncio.run(exercise())


def test_snapshot_survives_eviction_until_last_reader_releases(tmp_path, monkeypatch):
    import gc
    from run.extensions import describe_local_asset
    from web.services import media_snapshot

    monkeypatch.setattr(media_snapshot, "_MAX_ITEMS", 1)
    snapshots = []
    for name in ("image.png", "other.png"):
        image = tmp_path / name
        image.write_bytes(PNG)
        descriptor = describe_local_asset(tmp_path, "alice", {"path": str(image)})
        snapshots.append(media_snapshot.verified_snapshot(image, descriptor))
    path = snapshots[0].path
    assert path.read_bytes() == PNG
    snapshots.pop(0)
    gc.collect()
    assert not path.exists()
