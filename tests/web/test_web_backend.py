from __future__ import annotations

from tests.type_assertions import http_headers

from tests.type_assertions import require_present

import asyncio
import copy
import hashlib
import io
import yaml
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
from unittest.mock import patch

from events import RunEvent
from run.context import estimate_text_tokens
from agents._runtime.user_packages import create_user_agent_package
from provider.protocol.models import ModelCapabilities, ModelCatalogResponse
from provider.schema import ProviderError
from run.extensions import history_attachment_descriptors
from run.conversation import GuidanceInput
from run.scheduler import CronStore, normalize_task
from run.config import load_config
from run.cards import CARD_SCHEMA_VERSION, CardStore, IntegrationStore, compact
from tests.card_history_support import seed_history
from run.history import find_record, mutate_registry_record
from run.history import (
    claim_pending_summary,
    close_session,
    finish_summary_claim,
    queue_summary,
    reserve_session,
)
from run.infra import LogStore
from run.memory import MemoryStore
from tests.support.memory_db import update_fragment_metadata
from run.config import PROMPT_SECTION_ORDER, build_prompt_bundle
from run.extensions import clear_model_capability_cache
from run.tasks import PlanStore, normalize_plan
from web.app import create_app
from web.auth import WebAuthConfig, WebAuthConfigError, resolve_client_ip
from web.errors import NotFoundError, WebServiceError
from web.service import ActiveRun, WebRunService, _usage_cache_tokens
from web.services import _paths as path_helpers
from web.services.artifact_resolver import DownloadArtifactResolver



def card_seed(root, session="s1", texts=("question", "answer"), *, user="alice", source="web", metadata=None, usage=None):
    (root / "config").mkdir(exist_ok=True)
    config = root / "config/global_config.yaml"
    if not config.exists():
        config.write_text('{}', encoding='utf-8')
    return seed_history(root, user, source, session, [
        {"role": "user" if n % 2 == 0 else "assistant", "content": text}
        for n, text in enumerate(texts)], metadata=metadata, usage=usage)


def card_compressor(request, *, root):
    result = compact(CardStore(root, request["user"]), request["source"], request["session_id"],
        summarize=lambda batch: {"current_work": {"objective": "保留原目标"},
            "success_cases": [], "failure_cases": [], "background": []})
    return {"compressed": True, "context": {"absorbed_cards": result.absorbed_count}}


class FakeService:
    def __init__(
        self, *, events: list[RunEvent] | None = None, failure: Exception | None = None
    ) -> None:
        self.events = events or []
        self.failure = failure
        self.cancel_event: threading.Event | None = None
        self.seen: dict[str, Any] = {}

    def health(self):
        if self.failure:
            raise self.failure
        return {"status": "ok", "service": "kemo-agent-web", "version": 1}

    def users(self):
        return [{"name": "alice"}]

    def sessions(
        self,
        user,
        *,
        source="web",
        query="",
        limit=50,
        before="",
        archive_date="",
    ):
        return {
            "user": user,
            "source": source,
            "query": query,
            "date": archive_date,
            "sessions": [],
            "has_more": False,
            "next_cursor": "",
        }

    def history(self, user, session_id, *, source="web"):
        return {
            "user": user,
            "source": source,
            "session_id": session_id,
            "messages": [],
        }

    def rename_session(self, user, session_id, title, *, source="web"):
        self.seen = {
            "user": user,
            "session_id": session_id,
            "title": title,
            "source": source,
        }
        return {
            "user": user,
            "source": source,
            "session": {
                "session_id": session_id,
                "window": "window-1",
                "title": title,
                "rounds": 1,
                "updated_at": "now",
            },
        }

    def delete_session(self, user, session_id, *, source="web", client_id=""):
        self.seen = {"user": user, "session_id": session_id, "source": source}
        if client_id:
            self.seen["client_id"] = client_id
        return {
            "user": user,
            "source": source,
            "session_id": session_id,
            "deleted": True,
        }

    def delete_all_sessions(self, user, *, source="web", client_id=""):
        self.seen = {"user": user, "source": source}
        return {
            "user": user,
            "source": source,
            "deleted": True,
            "deleted_sessions": 0,
            "deleted_windows": 0,
        }

    def compress_session(self, user, session_id, *, source="web"):
        self.seen = {"user": user, "session_id": session_id, "source": source}
        return {
            "user": user,
            "source": source,
            "session_id": session_id,
            "requested": True,
            "compressed": True,
            "rounds_removed": 2,
            "summary_cache_exists": True,
            "context": {"rounds_removed": 2},
        }

    def extract_session_memory(self, user, session_id, *, source="web"):
        self.seen = {"user": user, "session_id": session_id, "source": source}
        return {
            "status": "completed",
            "user": user,
            "source": source,
            "session_id": session_id,
            "round": 2,
            "candidates": 1,
            "extraction": {"status": "completed", "candidate_count": 1},
        }

    def settings(self, user):
        return {"user": user, "schema_version": 1}

    def stream_chat(
        self,
        user,
        session_id,
        prompt,
        *,
        cancel_event,
        run_id="",
        source="web",
        client_id="",
        **kwargs,
    ):
        self.cancel_event = cancel_event
        self.seen = {
            "user": user,
            "session_id": session_id,
            "prompt": prompt,
            "run_id": run_id,
        }
        if client_id:
            self.seen["client_id"] = client_id
        if source != "web":
            self.seen["source"] = source
        self.seen.update(kwargs)
        return iter(self.events)

    def stream_plan(
        self, user, session_id, plan_id, *, cancel_event, run_id="", source="web", client_id=""
    ):
        self.cancel_event = cancel_event
        self.seen = {
            "user": user,
            "session_id": session_id,
            "plan_id": plan_id,
            "run_id": run_id,
        }
        if client_id:
            self.seen["client_id"] = client_id
        if source != "web":
            self.seen["source"] = source
        return iter(self.events)


class WebBackendTests(unittest.TestCase):
    def test_chat_model_discovery_keeps_saved_credentials_server_side(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(json.dumps({
            "schema_version": 1, "provider_security": {"allowed_hosts": ["chat.test"]},
        }), "utf-8")
        config_path = root / "users" / "alice" / "user_config.yaml"
        config_path.write_text(json.dumps({
            "schema_version": 1,
            "provider": {
                "type": "chat", "base_url": "https://chat.test",
                "model": "current-model", "api_key": "chat-secret-never-expose",
            },
        }), "utf-8")
        original = config_path.read_bytes()
        app = create_app(service=WebRunService(root))
        with patch("web.services.provider_models.urllib.request.build_opener") as factory:
            opener = factory.return_value
            opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                "object": "list", "data": [
                    {"id": "current-model", "owned_by": "vendor", "secret": "must-not-expose"},
                    {"id": "next-model", "owned_by": "vendor"},
                    {"id": "next-model", "owned_by": "vendor"},
                ],
            }).encode()
            response = self.request(app, "GET", "/api/users/alice/provider/chat-models")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["protocol"], "chat")
        self.assertEqual(response.json()["count"], 2)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://chat.test/v1/models")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer chat-secret-never-expose")
        self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 20)
        self.assertNotIn("chat-secret", response.text)
        self.assertNotIn("must-not-expose", response.text)
        self.assertEqual(config_path.read_bytes(), original)

    def test_chat_model_discovery_rejects_kemo_without_network_request(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(json.dumps({"schema_version": 1}), "utf-8")
        (root / "users" / "alice" / "user_config.yaml").write_text(json.dumps({
            "schema_version": 1,
            "provider": {"type": "kemo", "model": "kemo-model", "api_key": "kemo-secret"},
        }), "utf-8")
        with patch("web.services.provider_models.urllib.request.build_opener") as factory:
            response = self.request(create_app(service=WebRunService(root)), "GET", "/api/users/alice/provider/chat-models")
        self.assertEqual(response.status_code, 400)
        factory.assert_not_called()

    def test_chat_model_discovery_failure_never_leaks_upstream_body_or_credentials(self) -> None:
        import urllib.error

        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(json.dumps({
            "schema_version": 1, "provider_security": {"allowed_hosts": ["chat.test"]},
        }), "utf-8")
        (root / "users" / "alice" / "user_config.yaml").write_text(json.dumps({
            "schema_version": 1,
            "provider": {"type": "chat", "base_url": "https://chat.test/v1", "model": "current", "api_key": "private-secret"},
        }), "utf-8")
        app = create_app(service=WebRunService(root))
        for payload in [b"invalid-private-secret", b'{"data":[{"id":null}]}', b'{"data":{}}']:
            with self.subTest(payload=payload), patch("web.services.provider_models.urllib.request.build_opener") as factory:
                factory.return_value.open.return_value.__enter__.return_value.read.return_value = payload
                response = self.request(app, "GET", "/api/users/alice/provider/chat-models")
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("private-secret", response.text)
        with patch("web.services.provider_models.urllib.request.build_opener") as factory:
            factory.return_value.open.side_effect = urllib.error.HTTPError(
                "https://chat.test/v1/models", 401, "private-secret", http_headers({}), io.BytesIO(b"private-secret"),
            )
            response = self.request(app, "GET", "/api/users/alice/provider/chat-models")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("private-secret", response.text)

    def test_kemo_model_discovery_uses_only_saved_private_protocol_config(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1, "provider_security": {"allowed_hosts": ["chat.test", "gateway.test"]}}), "utf-8"
        )
        config_path = root / "users" / "alice" / "user_config.yaml"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "chat",
                        "base_url": "https://chat.test/v1",
                        "model": "chat-model",
                        "api_key": "chat-secret",
                    },
                }
            ),
            "utf-8",
        )
        app = create_app(service=WebRunService(root))

        with patch("web.services.settings.KemoGatewayAdapter.models") as discover:
            blocked = self.request(app, "GET", "/api/users/alice/provider/models")
        self.assertEqual(blocked.status_code, 400)
        discover.assert_not_called()

        saved = {
            "schema_version": 1,
            "provider": {
                "type": "kemo",
                "base_url": "https://gateway.test",
                "model": "deepseek-deepseek-v4-flash",
                "api_key": "gateway-secret",
            },
        }
        config_path.write_text(json.dumps(saved), "utf-8")
        original = config_path.read_bytes()
        catalog = ModelCatalogResponse.model_validate(
            {
                "protocol_version": "2.0",
                "supported_protocol_versions": ["2.0"],
                "object": "kemo.model_list",
                "count": 1,
                "data": [
                    {
                        "id": "deepseek-deepseek-v4-flash",
                        "object": "kemo.model",
                        "provider_id": "deepseek",
                        "provider_model": "deepseek-v4-flash",
                        "task": "llm",
                        "capabilities_available": True,
                        "capabilities_url": "/model/models/deepseek-deepseek-v4-flash/capabilities",
                    }
                ],
            }
        )
        with patch(
            "web.services.settings.KemoGatewayAdapter.models", return_value=catalog
        ) as discover:
            response = self.request(app, "GET", "/api/users/alice/provider/models")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertTrue(response.json()["api_valid"])
        self.assertEqual(response.json()["data"][0]["id"], "deepseek-deepseek-v4-flash")
        discover.assert_called_once_with(task="llm")
        self.assertEqual(config_path.read_bytes(), original)

    def test_kemo_model_capabilities_use_catalog_url_and_keep_credentials_server_side(
        self,
    ) -> None:
        clear_model_capability_cache()
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1}), "utf-8"
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "kemo",
                        "base_url": "https://capabilities-gateway.test",
                        "model": "mapped-model",
                        "api_key": "gateway-secret-never-expose",
                        "reasoning_effort": "max",
                    },
                }
            ),
            "utf-8",
        )
        service = WebRunService(root)
        app = create_app(service=service)
        catalog = ModelCatalogResponse.model_validate(
            {
                "protocol_version": "2.0",
                "supported_protocol_versions": ["2.0"],
                "count": 1,
                "data": [
                    {
                        "id": "mapped-model",
                        "provider_id": "test",
                        "provider_model": "mapped-upstream",
                        "task": "llm",
                        "capabilities_available": True,
                        "capabilities_url": "/model/models/mapped-model/capabilities",
                    }
                ],
            }
        )
        capabilities = ModelCapabilities.model_validate(
            {
                "protocol_version": "2.0",
                "model": "mapped-model",
                "provider_id": "test",
                "provider_model": "mapped-upstream",
                "task": "llm",
                "limits": {"context_window": 2000000, "max_input_tokens": 1500000},
                "reasoning": {
                    "supported": True,
                    "efforts": ["minimal", "low", "medium", "high", "max"],
                    "summary": True,
                    "returns": ["none", "summary", "auto"],
                },
                "extensions": {
                    "reasoning_effort_map": {"max": "high"},
                    "reasoning_policy": {"mode": "mapped", "collapsed": True},
                },
            }
        )
        with (
            patch(
                "web.services.settings.KemoGatewayAdapter.models",
                side_effect=[catalog, catalog.model_copy(update={"data": [
                    catalog.data[0].model_copy(update={"capabilities_url": "/model/refreshed/mapped-model/capabilities"}),
                ]})],
            ) as discover,
            patch(
                "web.services.settings.KemoGatewayAdapter.capabilities",
                side_effect=[capabilities, capabilities.model_copy(update={"limits":
                    capabilities.limits.model_copy(update={"max_input_tokens": 1400000})})],
            ) as read_capabilities,
        ):
            response = self.request(
                app,
                "GET",
                "/api/users/alice/provider/model-capabilities?model=mapped-model",
            )
            overview = self.request(app, "GET", "/api/users/alice/overview")
            refreshed = self.request(app, "GET", "/api/users/alice/provider/model-capabilities?model=mapped-model&refresh=true")
            refreshed_overview = self.request(app, "GET", "/api/users/alice/overview")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(overview.status_code, 200, overview.text)
        snapshot = overview.json()["context_snapshot"]
        self.assertEqual(snapshot["capacity_tokens"], 1000000)
        self.assertEqual(snapshot["input_limit_tokens"], 1500000)
        self.assertEqual(snapshot["compression_threshold"], 384_000)
        self.assertEqual(snapshot["input_limit_source"], "max_input_tokens")
        self.assertEqual(snapshot["context_window_tokens"], 2000000)
        self.assertEqual(snapshot["context_window_source"], "model")
        self.assertEqual(snapshot["output_reserve_tokens"], 10000)
        self.assertFalse(snapshot["capability_unknown"])
        self.assertIsNone(snapshot["request_output_limit_tokens"])
        self.assertFalse(overview.json()["context_window"]["tokens"]["capability_unknown"])
        self.assertEqual(snapshot["compression_ratio"], .3)
        self.assertEqual(snapshot["compression_target_tokens"], 0)
        self.assertEqual(response.headers["cache-control"], "no-store")
        payload = response.json()
        self.assertEqual(
            payload["capabilities"]["reasoning"]["efforts"],
            ["minimal", "low", "medium", "high", "max"],
        )
        self.assertTrue(
            payload["capabilities"]["extensions"]["reasoning_policy"]["collapsed"]
        )
        self.assertNotIn("gateway-secret-never-expose", response.text)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(refreshed_overview.status_code, 200, refreshed_overview.text)
        self.assertEqual(refreshed_overview.json()["context_snapshot"]["input_limit_tokens"], 1400000)
        self.assertEqual(discover.call_count, 2)
        self.assertEqual([call.kwargs for call in discover.call_args_list], [{"task": "llm"}] * 2)
        self.assertEqual([call.kwargs["capabilities_url"] for call in read_capabilities.call_args_list], [
            "/model/models/mapped-model/capabilities", "/model/refreshed/mapped-model/capabilities",
        ])

        for status in (401, 403, 404, 502):
            with self.subTest(status=status):
                clear_model_capability_cache()
                with (
                    patch("web.services.settings.KemoGatewayAdapter.models", return_value=catalog),
                    patch("web.services.settings.KemoGatewayAdapter.capabilities",
                          side_effect=ProviderError("failed", status_code=status)),
                ):
                    failed = self.request(
                        app,
                        "GET",
                        "/api/users/alice/provider/model-capabilities?model=mapped-model&refresh=true",
                    )
                self.assertEqual(failed.status_code, status)

    def test_file_sorting_precedes_pagination_in_all_areas(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        specs = [
            ("z.txt", 3, 10), ("a.txt", 9, 30), ("b.txt", 1, 20),
            ("c.txt", 5, 40), ("d.txt", 5, 40), ("e.txt", 2, 50),
            ("f.txt", 8, 60), ("g.txt", 4, 70),
        ]
        for scope in ("file_upload", "download", "tmp"):
            directory = root / "tmp" if scope == "tmp" else root / "users/alice" / scope
            directory.mkdir(parents=True, exist_ok=True)
            for name, size, modified in specs:
                target = directory / name
                target.write_bytes(b"x" * size)
                os.utime(target, (1700000000 + modified, 1700000000 + modified))
            listing = service.tmp_files if scope == "tmp" else lambda **kw: service.files("alice", scope, **kw)
            for field, index in (("name", 0), ("size", 1), ("updated_at", 2)):
                for order in ("asc", "desc"):
                    with self.subTest(scope=scope, field=field, order=order):
                        expected = sorted(specs, key=lambda item: item[0])
                        expected.sort(key=lambda item: item[index], reverse=order == "desc")
                        first = listing(sort_by=field, sort_order=order)
                        second = listing(sort_by=field, sort_order=order, page=2)
                        self.assertEqual(
                            [item["name"] for item in first["entries"] + second["entries"]],
                            [item[0] for item in expected],
                        )
                        self.assertEqual(first["pagination"]["total_items"], 8)
                        self.assertEqual(first["sort_by"], field)
                        self.assertEqual(first["sort_order"], order)

    def test_file_sorting_hydrates_directories_and_sorts_recursive_search(self) -> None:
        _, root = self.make_root()
        base = root / "users/alice/file_upload"
        for name, size, modified in (("a-folder", 1, 10), ("z-folder", 9, 30)):
            folder = base / name
            folder.mkdir(parents=True, exist_ok=True)
            child = folder / "target.txt"
            child.write_bytes(b"x" * size)
            os.utime(child, (1700000000 + modified, 1700000000 + modified))
            os.utime(folder, (1700000000, 1700000000))
        (base / "large.txt").write_bytes(b"x" * 100)
        service = WebRunService(root)
        for field in ("size", "updated_at"):
            with self.subTest(field=field):
                first = service.files("alice", "file_upload", sort_by=field, sort_order="desc", page_size=1)
                self.assertEqual(first["entries"][0]["name"], "z-folder")
                self.assertEqual(first["entries"][0]["size"], 9)
                self.assertEqual(first["entries"][0]["updated_at"], 1700000030)
                self.assertEqual(first["entries"][0]["child_count"], 1)
                found = service.files("alice", "file_upload", search="target", sort_by=field, sort_order="desc", page_size=1)
                self.assertEqual(found["entries"][0]["relative_path"], "z-folder/target.txt")
                self.assertEqual(found["pagination"]["total_items"], 2)
        nested = service.files("alice", "file_upload", path="a-folder", sort_by="size")
        self.assertEqual(nested["entries"][0]["relative_path"], "a-folder/target.txt")

    def test_file_sorting_api_parameters_and_validation(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        app = create_app(service=service)
        for endpoint in ("/api/users/alice/files/file_upload", "/api/users/alice/files/download", "/api/tmp"):
            with self.subTest(endpoint=endpoint):
                response = self.request(app, "GET", endpoint + "?sort_by=size&sort_order=desc")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["sort_by"], "size")
                self.assertEqual(response.json()["sort_order"], "desc")
                for query in ("sort_by=invalid", "sort_order=invalid"):
                    # The app normalizes FastAPI validation failures to HTTP 400.
                    self.assertEqual(self.request(app, "GET", endpoint + "?" + query).status_code, 400)
        invalid_options: list[dict[str, Any]] = [{"sort_by": "invalid"}, {"sort_order": "invalid"}]
        for options in invalid_options:
            with self.assertRaises(WebServiceError):
                service.tmp_files(**options)
            with self.assertRaises(WebServiceError):
                service.files("alice", "file_upload", **options)

    def test_file_space_lists_six_items_per_page_for_all_areas(self) -> None:
        _, root = self.make_root()
        upload_root = root / "users" / "alice" / "file_upload"
        download_root = root / "users" / "alice" / "download"
        tmp_root = root / "tmp"
        for directory in (upload_root, download_root, tmp_root):
            directory.mkdir(parents=True, exist_ok=True)
            for index in range(7):
                (directory / f"item-{index}.txt").write_text(str(index), "utf-8")
        nested = upload_root / "screenshots"
        nested.mkdir()
        (nested / "target.png").write_bytes(b"png")
        service = WebRunService(root)

        first = service.files("alice", "file_upload", page=1, page_size=6)
        self.assertEqual(len(first["entries"]), 6)
        self.assertEqual(first["entries"][0]["type"], "directory")
        self.assertEqual(first["pagination"]["total_items"], 8)
        self.assertEqual(first["pagination"]["total_pages"], 2)
        self.assertTrue(first["pagination"]["has_next"])

        last = service.files("alice", "file_upload", page=99, page_size=6)
        self.assertEqual(last["pagination"]["page"], 2)
        self.assertEqual(len(last["entries"]), 2)
        self.assertFalse(last["pagination"]["has_next"])

        nested_page = service.files(
            "alice", "file_upload", path="screenshots", page=1, page_size=6
        )
        self.assertEqual(
            [entry["relative_path"] for entry in nested_page["entries"]],
            ["screenshots/target.png"],
        )
        search_page = service.files(
            "alice", "file_upload", search="target", page=1, page_size=6
        )
        self.assertEqual(
            [entry["relative_path"] for entry in search_page["entries"]],
            ["screenshots/target.png"],
        )

        download_page = service.files("alice", "download", page=1, page_size=6)
        tmp_page = service.tmp_files(page=1, page_size=6)
        self.assertEqual(len(download_page["entries"]), 6)
        self.assertEqual(len(tmp_page["entries"]), 6)

        response = self.request(
            create_app(service=service),
            "GET",
            "/api/users/alice/files/file_upload?page=2&page_size=6",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["pagination"]["page"], 2)
        self.assertEqual(len(response.json()["entries"]), 2)

    def test_normal_file_browsing_keeps_global_summary_but_has_a_hard_scan_budget(self) -> None:
        _, root = self.make_root()
        upload_root = root / "users" / "alice" / "file_upload"
        current = upload_root / "deep"
        for index in range(12):
            current.mkdir(parents=True, exist_ok=True)
            (current / f"level-{index}.txt").write_text("x", "utf-8")
            current = current / f"nested-{index}"
        service = WebRunService(root)

        with (
            patch("web.services._paths._DIRECTORY_SCAN_MAX_ENTRIES", 5),
            patch(
                "web.services._paths._scandir_children",
                wraps=path_helpers._scandir_children,
            ) as scandir_children,
        ):
            page = service.files("alice", "file_upload", page=1, page_size=6)

        self.assertEqual([entry["relative_path"] for entry in page["entries"]], ["deep"])
        self.assertLessEqual(scandir_children.call_count, 8)
        self.assertEqual(page["summary"]["scanned_entries"], 5)
        self.assertTrue(page["summary"]["truncated"])

    def test_file_space_search_finds_files_and_folders_beyond_browse_budget(self) -> None:
        _, root = self.make_root()
        download_root = root / "users" / "alice" / "download"
        early = download_root / "aaa"
        early.mkdir(parents=True)
        for index in range(20):
            (early / f"item-{index}.txt").write_text("x", "utf-8")
        (download_root / "研究笔记.md").write_text("x", "utf-8")
        (download_root / "研究资料").mkdir()
        (download_root / "研究资料" / "Straße.txt").write_text("test", "utf-8")
        (download_root / ".ignore").write_text("研究笔记.md\n", "utf-8")
        app = create_app(service=WebRunService(root))
        endpoint = "/api/users/alice/files/download"

        with patch("web.services._paths._DIRECTORY_SCAN_MAX_ENTRIES", 5):
            browse = self.request(app, "GET", endpoint).json()
            first = self.request(app, "GET", endpoint + "?path=aaa&search=研究&page_size=1")
            last = self.request(app, "GET", endpoint + "?search=研究&page_size=1&page=3")
            by_path = self.request(app, "GET", endpoint + "?search=研究资料/strasse")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(last.status_code, 200, last.text)
        self.assertEqual(by_path.status_code, 200, by_path.text)
        page = first.json()
        self.assertTrue(browse["summary"]["truncated"])
        self.assertEqual(browse["pagination"]["total_items"], 3)
        self.assertEqual(page["summary"], browse["summary"])
        self.assertFalse(page["search_truncated"])
        self.assertEqual(page["pagination"]["total_items"], 3)
        self.assertEqual([(e["type"], e["name"], e["relative_path"], e["child_count"], e["size"]) for e in page["entries"]],
                         [("directory", "研究资料", "研究资料", 1, 4)])
        self.assertEqual([(e["type"], e["relative_path"]) for e in last.json()["entries"]],
                         [("file", "研究笔记.md")])
        self.assertEqual([e["relative_path"] for e in by_path.json()["entries"]], ["研究资料/Straße.txt"])

    def test_file_space_search_reports_its_own_entry_and_depth_limits(self) -> None:
        _, root = self.make_root()
        directory = root / "users/alice/download"
        nested = directory / "first/second"
        nested.mkdir(parents=True)
        (nested / "目标.md").write_text("x", "utf-8")
        service = WebRunService(root)

        with patch.object(path_helpers, "_DIRECTORY_SEARCH_MAX_ENTRIES", 1):
            limited = service.files("alice", "download", search="不存在")
        self.assertFalse(limited["summary"]["truncated"])
        self.assertTrue(limited["search_truncated"])
        self.assertEqual(limited["entries"], [])
        with patch.object(path_helpers, "_DIRECTORY_SCAN_MAX_DEPTH", 1):
            shallow = service.files("alice", "download", search="目标", refresh=True)
        self.assertTrue(shallow["search_truncated"])
        self.assertEqual(shallow["entries"], [])
        restored = service.files("alice", "download", search="目标", refresh=True)
        self.assertFalse(restored["search_truncated"])
        self.assertEqual([e["relative_path"] for e in restored["entries"]], ["first/second/目标.md"])

    def test_file_space_cannot_mistake_missing_search_component_for_no_matches(self) -> None:
        _, root = self.make_root()
        (root / "users/alice/download").mkdir(parents=True)
        app = create_app(service=WebRunService(root))
        endpoint = "/api/users/alice/files/download"
        with patch("run.infra.file_search._fd_binary", return_value=root / "missing-fd"):
            search = self.request(app, "GET", endpoint + "?search=target")
            browse = self.request(app, "GET", endpoint)
        self.assertEqual(search.status_code, 500)
        self.assertIn("内置文件搜索组件未能运行", search.text)
        self.assertEqual(browse.status_code, 200)

    def test_file_summary_cache_is_reused_and_web_mutations_invalidate_it(self) -> None:
        _, root = self.make_root()
        upload_root = root / "users" / "alice" / "file_upload"
        upload_root.mkdir(parents=True, exist_ok=True)
        (upload_root / "first.txt").write_text("first", "utf-8")
        service = WebRunService(root)

        with (
            patch.object(path_helpers, "_scan_directory_summary", wraps=path_helpers._scan_directory_summary) as scan_summary,
            patch.object(path_helpers, "_scan_direct_children", wraps=path_helpers._scan_direct_children) as scan_direct,
        ):
            first = service.files("alice", "file_upload")
            second = service.files("alice", "file_upload")
            found = service.files("alice", "file_upload", search="first")
            self.assertEqual(scan_summary.call_count, 1)
            self.assertEqual(scan_direct.call_count, 1)
            self.assertEqual(first["summary"], second["summary"])
            self.assertEqual(found["entries"], first["entries"])

            service.save_file(
                "alice",
                "file_upload",
                "nested/second.txt",
                b"second",
            )
            refreshed = service.files("alice", "file_upload")

        self.assertEqual(scan_summary.call_count, 2)
        self.assertEqual(refreshed["summary"]["total_files"], 2)
        self.assertEqual(refreshed["summary"]["total_dirs"], 1)
        self.assertEqual(refreshed["pagination"]["total_items"], 2)

    def test_file_space_explicit_refresh_reloads_search_and_browse(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        for area, endpoint in (
            (root / "users/alice/download", "/api/users/alice/files/download"),
            (root / "tmp", "/api/tmp"),
        ):
            with self.subTest(endpoint=endpoint):
                area.mkdir(parents=True, exist_ok=True)
                first = self.request(app, "GET", endpoint)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(first.json()["entries"], [])
                self.assertEqual(self.request(app, "GET", endpoint + "?search=fresh").json()["entries"], [])
                (area / "fresh.txt").write_text("fresh", "utf-8")
                cached = self.request(app, "GET", endpoint + "?search=fresh")
                self.assertEqual(cached.json()["entries"], [])
                refreshed = self.request(app, "GET", endpoint + "?search=fresh&refresh=true")
                self.assertEqual(refreshed.status_code, 200, refreshed.text)
                self.assertEqual([item["name"] for item in refreshed.json()["entries"]], ["fresh.txt"])
                browse = self.request(app, "GET", endpoint)
                self.assertEqual(browse.status_code, 200, browse.text)
                self.assertEqual(browse.json()["entries"], refreshed.json()["entries"])

    def test_file_space_larger_page_keeps_both_snapshots(self) -> None:
        _, root = self.make_root()
        directory = root / "users/alice/download"
        for index in range(12):
            (directory / f"folder-{index}").mkdir(parents=True)
        service = WebRunService(root)
        first = service.files("alice", "download", page_size=12)
        self.assertEqual(len(first["entries"]), 12)
        with patch.object(path_helpers, "_scandir_children", wraps=path_helpers._scandir_children) as scan:
            self.assertEqual(service.files("alice", "download", page_size=12), first)
        scan.assert_not_called()

    def test_file_space_cold_scan_does_not_block_auth_status(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        scan = path_helpers._scan_directory_summary

        async def check(endpoint: str) -> None:
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            release = threading.Event()

            def paused_scan(directory: Path):
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(release.wait(5), "冷扫描占住了事件循环")
                return scan(directory)

            transport = httpx.ASGITransport(app=app)
            with patch.object(path_helpers, "_scan_directory_summary", paused_scan):
                async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                    listing = asyncio.create_task(client.get(endpoint))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=2)
                        auth = await asyncio.wait_for(client.get("/api/auth/status"), timeout=2)
                        self.assertEqual(auth.status_code, 200, auth.text)
                        self.assertFalse(listing.done(), "认证状态必须在释放冷扫描之前返回")
                    finally:
                        release.set()
                        response = await listing
            self.assertEqual(response.status_code, 200, response.text)

        for endpoint in ("/api/users/alice/files/download", "/api/tmp"):
            with self.subTest(endpoint=endpoint):
                asyncio.run(check(endpoint))

    def test_file_space_excludes_linked_and_hidden_children(self) -> None:
        _, root = self.make_root()
        directory = root / "users/alice/download"
        directory.mkdir(parents=True, exist_ok=True)
        outside = root / "outside"
        outside.mkdir()
        (outside / "foreign.txt").write_text("not visible", "utf-8")
        link = directory / "linked"
        if os.name == "nt":
            import subprocess

            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        for name in ("plain.txt", ".hidden.txt", "__pycache__"):
            (directory / name).write_text("sample", "utf-8")

        service = WebRunService(root)
        browse = service.files("alice", "download")
        self.assertEqual([item["name"] for item in browse["entries"]], ["plain.txt"])
        self.assertEqual(browse["summary"]["scanned_entries"], 1)
        for query in ("linked", "foreign", "hidden", "__pycache__"):
            self.assertEqual(service.files("alice", "download", search=query)["entries"], [])

        folder = directory / "folder"
        folder.mkdir()
        service.files("alice", "download", refresh=True, page=2, page_size=1)
        folder.rmdir()
        link.rename(folder)
        entry = service.files("alice", "download", page_size=1)["entries"][0]
        self.assertEqual((entry["name"], entry["size"], entry["child_count"]), ("folder", 0, 0))

    def test_generated_artifact_resolves_nested_move_by_checksum(self) -> None:
        _, root = self.make_root()
        download_root = root / "users" / "alice" / "download"
        original = download_root / "generated.png"
        original.parent.mkdir(parents=True, exist_ok=True)
        payload = b"generated-media-payload"
        original.write_bytes(payload)
        checksum = hashlib.sha256(payload).hexdigest()

        moved = download_root / "reports" / "figures" / "framework.png"
        moved.parent.mkdir(parents=True)
        original.replace(moved)
        service = WebRunService(root)

        resolved, media_type = service.download_artifact(
            "alice",
            checksum,
            path="generated.png",
            size=len(payload),
        )
        self.assertTrue(resolved.samefile(moved))
        self.assertEqual(media_type, "image/png")
        resolver = service._download_artifact_resolver
        with patch.object(
            resolver,
            "_file_sha256",
            side_effect=AssertionError("缓存命中时不应重新读取完整文件"),
        ):
            cached, _ = service.download_artifact(
                "alice",
                checksum,
                path="generated.png",
                size=len(payload),
            )
        self.assertTrue(cached.samefile(moved))

        response = self.request(
            create_app(service=service),
            "GET",
            f"/api/users/alice/artifacts/{checksum}?path=generated.png&size={len(payload)}",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, payload)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertIn("inline", response.headers["content-disposition"])

        missing = self.request(
            create_app(service=service),
            "GET",
            f"/api/users/alice/artifacts/{'0' * 64}?path=generated.png&size={len(payload)}",
        )
        self.assertEqual(missing.status_code, 404)

    def test_generated_artifact_lookup_is_bounded_and_negative_cached(self) -> None:
        _, root = self.make_root()
        download_root = root / "users" / "alice" / "download"
        download_root.mkdir(parents=True, exist_ok=True)
        (download_root / "one.bin").write_bytes(b"a")
        (download_root / "two.bin").write_bytes(b"b")

        resolver = DownloadArtifactResolver(
            max_cache_entries=2,
            negative_ttl_seconds=30,
            max_scanned_files=10,
            max_hash_candidates=1,
        )
        with self.assertRaisesRegex(WebServiceError, "检索范围过大"):
            resolver.resolve(
                download_root,
                hashlib.sha256(b"missing").hexdigest(),
                path="missing.bin",
                expected_size=1,
            )

        with patch(
            "web.services.artifact_resolver.os.walk",
            side_effect=AssertionError("短期失败缓存命中时不应再次扫盘"),
        ):
            with self.assertRaisesRegex(WebServiceError, "检索范围过大"):
                resolver.resolve(
                    download_root,
                    hashlib.sha256(b"missing").hexdigest(),
                    path="missing.bin",
                    expected_size=1,
                )

        empty_root = root / "users" / "alice" / "download-empty"
        empty_root.mkdir(parents=True)
        missing_checksum = hashlib.sha256(b"not-created").hexdigest()
        with self.assertRaises(NotFoundError):
            resolver.resolve(
                empty_root,
                missing_checksum,
                path="missing.bin",
                expected_size=11,
            )
        with patch(
            "web.services.artifact_resolver.os.walk",
            side_effect=AssertionError("负缓存命中时不应再次扫盘"),
        ):
            with self.assertRaises(NotFoundError):
                resolver.resolve(
                    empty_root,
                    missing_checksum,
                    path="missing.bin",
                    expected_size=11,
                )
        self.assertLessEqual(len(resolver._cache), resolver.max_cache_entries)

    def test_disabled_prompt_sections_are_reported_as_disabled(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1}), "utf-8"
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "expand": {
                        "prompt_injection": False,
                    },
                    "perception": {
                        "prompt_injection": False,
                    },
                }
            ),
            "utf-8",
        )
        app = create_app(service=WebRunService(root))

        prompt = self.request(app, "GET", "/api/users/alice/prompt/sections")
        self.assertEqual(prompt.status_code, 200, prompt.text)
        prompt_states = {
            item["name"]: item["status"] for item in prompt.json()["sections"]
        }
        self.assertNotIn("expand_data", prompt_states)
        self.assertEqual(prompt.json()["source_policy"]["expand"]["injection_mode"], "disabled")
        self.assertNotIn("perception", prompt_states)

        runtime = self.request(
            app,
            "GET",
            "/api/users/alice/runtime/status?sections=prompt",
        )
        self.assertEqual(runtime.status_code, 200, runtime.text)
        runtime_states = {
            item["id"]: item["state"]
            for item in runtime.json()["prompt"]["components"]
        }
        self.assertNotIn("expand_data", runtime_states)
        self.assertEqual(runtime.json()["prompt"]["dynamic_tail"], {})
        self.assertNotIn("perception", runtime_states)
        self.assertNotIn("[expand_data]", runtime.json()["prompt"]["content"])
        self.assertNotIn("[perception]", runtime.json()["prompt"]["content"])

    def test_runtime_and_overview_prompt_state_isolated_by_source_and_session(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider_security": {"allowed_hosts": ["example.test"]},
                    "history": {"schema_version": 3},
                    "memory": {"storage_schema_version": 4},
                    "agents": {"max_rounds": 30, "token_limit": 100000},
                    "tools": {"enabled": True},
                }
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "chat",
                        "base_url": "https://example.test/v1",
                        "model": "test-model",
                    },
                }
            ),
            "utf-8",
        )
        reserve_session(root, "alice", "web", "scope-a")
        reserve_session(root, "alice", "web", "scope-b")
        store = PlanStore(root, "alice")
        for session_id, title in (
            ("scope-a", "A-only plan"),
            ("scope-b", "B-must-not-appear"),
        ):
            store.create(
                normalize_plan(
                    title=title,
                    description=f"{title} description",
                    user="alice",
                    source="web",
                    session_id=session_id,
                    status="approved",
                    steps=[
                        {
                            "step_id": "step_1",
                            "title": "Inspect",
                            "description": "read-only",
                            "tool_name": None,
                            "tool_arguments": {},
                            "critical": True,
                        }
                    ],
                )
            )

        service = WebRunService(root)
        with patch(
            "web.services.runtime_status_aggregate.build_prompt_bundle",
            wraps=build_prompt_bundle,
        ) as build_bundle:
            scoped = service.runtime_status(
                "alice",
                source="web",
                session_id="scope-a",
                sections="summary,prompt",
            )
            self.assertTrue(
                any(
                    call.kwargs.get("source") == "web"
                    and call.kwargs.get("session_id") == "scope-a"
                    for call in build_bundle.call_args_list
                )
            )

        self.assertNotIn("A-only plan", scoped["prompt"]["content"])
        prompt_text = json.dumps(scoped["prompt"]["dynamic_tail"], ensure_ascii=False)
        self.assertIn("A-only plan", prompt_text)
        self.assertNotIn("B-must-not-appear", prompt_text)
        self.assertNotIn("scope-b", prompt_text)

        new_session = service.runtime_status(
            "alice",
            source="web",
            session_id="",
            sections="summary,prompt",
        )
        self.assertNotIn("A-only plan", new_session["prompt"]["content"])
        self.assertNotIn("B-must-not-appear", new_session["prompt"]["content"])

        overview = service.overview(
            "alice",
            source="web",
            session_id="scope-a",
        )
        self.assertEqual(overview["active_plan"]["title"], "A-only plan")
        self.assertTrue(
            all(
                "B-must-not-appear" not in str(item)
                for item in overview["activities"]
            )
        )

        start_page_overview = service.overview(
            "alice",
            source="web",
            session_id="",
        )
        self.assertIsNone(start_page_overview["active_plan"])

        from run.history import delete_session as delete_history_session

        self.assertGreater(
            delete_history_session(root, "alice", "web", "scope-a"),
            0,
        )
        cleaned_overview = WebRunService(root).overview(
            "alice",
            source="web",
            session_id="scope-a",
        )
        self.assertIsNone(cleaned_overview["active_plan"])
        self.assertIn(
            "A-only plan",
            [
                item["title"]
                for item in WebRunService(root).tasks(
                    "alice",
                    source="web",
                    session_id="scope-a",
                )["plans"]
            ],
        )

    def test_media_preview_is_inline_range_capable_and_enforces_limits(self) -> None:
        _, root = self.make_root()
        upload_root = root / "users" / "alice" / "file_upload"
        tmp_root = root / "tmp"
        upload_root.mkdir(parents=True, exist_ok=True)
        tmp_root.mkdir(parents=True, exist_ok=True)
        (upload_root / "small.png").write_bytes(b"\x89PNG\r\n\x1a\npreview")
        (upload_root / "track.mp3").write_bytes(b"0123456789")
        (tmp_root / "clip.mp4").write_bytes(b"abcdefghij")
        (upload_root / "notes.txt").write_text("not media", "utf-8")
        oversized = {
            "large.png": 10 * 1024 * 1024 + 1,
            "large.mp3": 100 * 1024 * 1024 + 1,
            "large.mp4": 300 * 1024 * 1024 + 1,
        }
        for filename, size in oversized.items():
            with (upload_root / filename).open("wb") as handle:
                handle.truncate(size)

        app = create_app(service=WebRunService(root))
        image = self.request(
            app,
            "GET",
            "/api/users/alice/files/file_upload/preview?path=small.png",
        )
        self.assertEqual(image.status_code, 200, image.text)
        self.assertEqual(image.headers["content-type"], "image/png")
        self.assertIn("inline", image.headers["content-disposition"])
        self.assertEqual(image.headers["x-content-type-options"], "nosniff")
        self.assertEqual(image.headers["cache-control"], "private, max-age=300")

        audio_range = self.request(
            app,
            "GET",
            "/api/users/alice/files/file_upload/preview?path=track.mp3",
            headers={"Range": "bytes=2-5"},
        )
        self.assertEqual(audio_range.status_code, 206, audio_range.text)
        self.assertEqual(audio_range.content, b"2345")
        self.assertEqual(audio_range.headers["content-range"], "bytes 2-5/10")
        self.assertEqual(audio_range.headers["accept-ranges"], "bytes")

        video_range = self.request(
            app,
            "GET",
            "/api/tmp/preview?path=clip.mp4",
            headers={"Range": "bytes=4-7"},
        )
        self.assertEqual(video_range.status_code, 206, video_range.text)
        self.assertEqual(video_range.content, b"efgh")
        self.assertEqual(video_range.headers["content-type"], "video/mp4")

        for filename in oversized:
            rejected = self.request(
                app,
                "GET",
                f"/api/users/alice/files/file_upload/preview?path={filename}",
            )
            self.assertEqual(rejected.status_code, 400, rejected.text)
            self.assertIn("预览上限", rejected.json()["error"]["message"])

        text_preview = self.request(
            app,
            "GET",
            "/api/users/alice/files/file_upload/preview?path=notes.txt",
        )
        self.assertEqual(text_preview.status_code, 200, text_preview.text)
        self.assertTrue(text_preview.headers["content-type"].startswith("text/plain"))
        escaped = self.request(
            app,
            "GET",
            "/api/users/alice/files/file_upload/preview?path=..%2Fsmall.png",
        )
        self.assertEqual(escaped.status_code, 400, escaped.text)

    def test_media_preview_rejects_symbolic_links_when_supported(self) -> None:
        _, root = self.make_root()
        upload_root = root / "users" / "alice" / "file_upload"
        upload_root.mkdir(parents=True, exist_ok=True)
        outside = root / "outside.png"
        outside.write_bytes(b"outside")
        link = upload_root / "linked.png"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("当前系统不允许测试进程创建符号链接")
        response = self.request(
            create_app(service=WebRunService(root)),
            "GET",
            "/api/users/alice/files/file_upload/preview?path=linked.png",
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_upload_avoids_overwrite_and_chat_validates_attached_file_paths(
        self,
    ) -> None:
        _, root = self.make_root()
        captured: list[dict[str, Any]] = []

        def source(request, **_kwargs):
            captured.append(request)
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        first = service.save_file("alice", "file_upload", "note.txt", b"first")
        second = service.save_file("alice", "file_upload", "note.txt", b"second")
        self.assertEqual(first["path"], "note.txt")
        self.assertFalse(first["renamed"])
        self.assertEqual(second["path"], "note (2).txt")
        self.assertTrue(second["renamed"])
        self.assertEqual(
            (root / "users" / "alice" / "file_upload" / "note.txt").read_bytes(),
            b"first",
        )
        self.assertEqual(
            (root / "users" / "alice" / "file_upload" / "note (2).txt").read_bytes(),
            b"second",
        )

        events = list(
            service.stream_chat(
                "alice",
                "upload-session",
                "读取附件",
                cancel_event=threading.Event(),
                uploaded_files=[second["path"]],
            )
        )
        self.assertEqual([event.type for event in events], ["done"])
        attached = captured[0]["uploaded_files"][0]
        self.assertEqual(attached["name"], "note (2).txt")
        self.assertEqual(attached["path"], "users/alice/file_upload/note (2).txt")
        self.assertEqual(attached["size"], 6)

        self.assertEqual(attached["mime_type"], "text/plain")
        self.assertEqual(attached["scope"], "file_upload")
        self.assertEqual(attached["relative_path"], "note (2).txt")
        self.assertFalse(attached["is_image"])
        self.assertRegex(attached["asset_id"], r"^asset_[0-9a-f]{32}$")
        self.assertRegex(attached["checksum_sha256"], r"^[0-9a-f]{64}$")
        attachment_only = list(
            service.stream_chat(
                "alice",
                "attachment-only",
                "",
                cancel_event=threading.Event(),
                uploaded_files=[first["path"]],
            )
        )
        self.assertEqual([event.type for event in attachment_only], ["done"])
        self.assertEqual(captured[-1]["prompt"], "")
        self.assertEqual(captured[-1]["uploaded_files"][0]["name"], "note.txt")
        with self.assertRaisesRegex(Exception, "上传文件不存在"):
            list(
                service.stream_chat(
                    "alice",
                    "missing-upload",
                    "读取附件",
                    cancel_event=threading.Event(),
                    uploaded_files=["missing.txt"],
                )
            )

    def test_image_attachment_thumbnail_survives_source_cleanup(self) -> None:
        _, root = self.make_root()
        image_bytes = io.BytesIO()
        Image.new("RGB", (1200, 800), (47, 126, 210)).save(
            image_bytes,
            format="PNG",
        )
        service = WebRunService(root)
        uploaded = service.save_file(
            "alice",
            "file_upload",
            "large-preview.png",
            image_bytes.getvalue(),
        )

        checksum = uploaded["checksum_sha256"]
        self.assertTrue(uploaded["thumbnail_available"])
        self.assertEqual(uploaded["media_kind"], "image")
        app = create_app(service=service)
        thumbnail_url = (
            f"/api/users/alice/attachment-thumbnails/{checksum}"
            "?path=large-preview.png"
        )
        preview = self.request(app, "GET", thumbnail_url)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.headers["content-type"], "image/webp")
        with Image.open(io.BytesIO(preview.content)) as thumbnail:
            self.assertLessEqual(thumbnail.width, 320)
            self.assertLessEqual(thumbnail.height, 240)

        service.delete_file("alice", "file_upload", "large-preview.png")
        retained = self.request(app, "GET", thumbnail_url)
        self.assertEqual(retained.status_code, 200, retained.text)
        self.assertEqual(retained.content, preview.content)

    def test_usage_cache_tokens_prefers_normalized_fields_and_preserves_zero(
        self,
    ) -> None:
        self.assertEqual(
            _usage_cache_tokens(
                {"cached_input_tokens": 12, "provider_raw": [{"cached_tokens": 3}]}
            ),
            12,
        )
        self.assertEqual(_usage_cache_tokens({"cached_prompt_tokens": 0}), 0)
        self.assertEqual(
            _usage_cache_tokens({"provider_raw": [{"cache_read_input_tokens": 7}]}),
            7,
        )

    def request(self: unittest.TestCase, app, method: str, url: str, **kwargs):
        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(invoke())

    def test_memory_schema_settings_probe_does_not_create_or_migrate_database(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text("memory:\n  storage_schema_version: 3\n", encoding="utf-8")
        (root / "users/alice/user_config.yaml").write_text("{}", encoding="utf-8")
        app = create_app(root=root)
        url = "/api/users/alice/settings"
        path = root / "users/alice/improve/memory.sqlite3"

        def settings_status():
            response = self.request(app, "GET", f"{url}?include_storage_status=true")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["schema_versions"]["memory_storage_schema"], 3)
            return response.json()["memory_storage"]

        plain = self.request(app, "GET", url)
        self.assertEqual(plain.status_code, 200, plain.text)
        self.assertNotIn("memory_storage", plain.json())
        self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": None, "state": "uninitialized"})
        self.assertFalse(path.parent.exists())

        path.mkdir(parents=True)
        self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": None, "state": "unavailable"})
        path.rmdir()
        path.write_bytes(b"not a SQLite database")
        self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": None, "state": "unavailable"})
        self.assertEqual(path.read_bytes(), b"not a SQLite database")
        path.unlink()

        with sqlite3.connect(path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": None, "state": "unavailable"})
            db.execute("INSERT INTO memory_meta VALUES ('schema_version', 'many')")
            db.commit()
            self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": None, "state": "unavailable"})
            db.execute("UPDATE memory_meta SET value='4' WHERE key='schema_version'")
            db.commit()
            before = path.read_bytes()
            self.assertEqual(settings_status(), {"target_schema": 6, "current_schema": 4, "state": "ready"})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone(), ("4",))
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("memory_meta",)])
        db.close()

    def skill_zip(self, files: dict[str, str | bytes]) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path, content in files.items():
                archive.writestr(path, content)
        return buffer.getvalue()

    def test_memory_prompt_injection_is_global_and_settings_reports_effective_value(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text("{}", "utf-8")
        (root / "users" / "alice" / "user_config.yaml").write_text("{}", "utf-8")
        (root / "users" / "alice" / "memory_temporary_important.md").write_text("HOT", "utf-8")
        service = WebRunService(root)
        app = create_app(service=service)
        self.assertTrue(service.settings("alice")["features"]["memory_injection"])
        response = self.request(app, "PATCH", "/api/global-config", json={
            "changes": {"memory": {"prompt_injection": False}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(load_config("alice", root)["memory"]["prompt_injection"])
        self.assertFalse(service.settings("alice")["features"]["memory_injection"])
        self.assertFalse(service.important_memory("alice")["lifecycle"]["prompt_eligible"])
        self.assertEqual(service.settings("alice")["provenance"]["memory.prompt_injection"], "global")

        path = root / "config" / "global_config.yaml"
        before = path.read_bytes()
        for invalid in ("false", 0, [], {}):
            response = self.request(app, "PATCH", "/api/global-config", json={
                "changes": {"memory": {"prompt_injection": invalid}},
            })
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(path.read_bytes(), before)
        response = self.request(app, "PATCH", "/api/users/alice/config", json={
            "changes": {"memory": {"prompt_injection": True}},
        })
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("仅支持全局配置", response.json()["error"]["message"])
        response = self.request(app, "PATCH", "/api/global-config", json={
            "changes": {"memory": {"prompt_injection": True}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(service.settings("alice")["features"]["memory_injection"])

    def test_user_memory_categories_are_persisted_isolated_and_globally_gated(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        global_path = root / "config/global_config.yaml"
        global_path.write_text("{}", "utf-8")
        for user in ("alice", "bob"):
            (root / f"users/{user}/user_config.yaml").write_text("{}", "utf-8")
        (root / "users/alice/memory_temporary_important.md").write_text("HOT", "utf-8")
        service = WebRunService(root)
        self.assertFalse(service.important_memory("alice")["lifecycle"]["prompt_eligible"])
        from run.memory import MemoryStore
        store = MemoryStore(root, "alice", {})
        store.create_fragment("seven_days", "source", "HOT")
        store.set_important_view_sources(["source.md"])
        app = create_app(service=service)
        for master in (False, True):
            response = self.request(app, "PATCH", "/api/global-config", json={
                "changes": {"memory": {"prompt_injection": master}},
            })
            self.assertEqual(response.status_code, 200, response.text)
            for tiered, important in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(master=master, tiered=tiered, important=important):
                    choices = {
                        "tiered_prompt_injection": tiered,
                        "important_prompt_injection": important,
                        "temporary_injection_limits": {"seven_days": 9},
                    }
                    response = self.request(app, "PATCH", "/api/users/alice/config", json={
                        "changes": {"memory": choices},
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    saved = yaml.safe_load((root / "users/alice/user_config.yaml").read_text("utf-8"))
                    self.assertEqual(saved["memory"], choices)
                    settings = service.settings("alice")
                    self.assertEqual(settings["features"]["memory_injection"], master)
                    self.assertEqual(settings["features"]["tiered_memory_injection"], master and tiered)
                    self.assertEqual(settings["features"]["important_memory_injection"], master and important)
                    self.assertEqual(service.important_memory("alice")["lifecycle"]["prompt_eligible"], master and important)
                    for field in ("tiered_prompt_injection", "important_prompt_injection"):
                        self.assertEqual(settings["provenance"][f"memory.{field}"], "user")
                    bob = service.settings("bob")
                    self.assertEqual(bob["features"]["tiered_memory_injection"], master)
                    self.assertEqual(bob["features"]["important_memory_injection"], master)
                    self.assertEqual(bob["provenance"]["memory.tiered_prompt_injection"], "default")
        self.assertEqual(yaml.safe_load(global_path.read_text("utf-8"))["memory"], {"prompt_injection": True})

    def test_split_memory_settings_round_trip_preserves_user_scope(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text("{}", "utf-8")
        path = root / "users/alice/user_config.yaml"
        path.write_text("memory:\n  tiered_prompt_injection: false\n  portrait_sources: [seven_days]\n", "utf-8")
        service = WebRunService(root)
        app = create_app(service=service)
        for field in ("temporary", "permanent"):
            settings = service.settings("alice")
            self.assertFalse(settings["features"][f"{field}_memory_injection"])
            self.assertEqual(settings["provenance"][f"memory.{field}_prompt_injection"], "user")
        for temporary, permanent in ((True, False), (False, True)):
            choices = {"temporary_prompt_injection": temporary, "permanent_prompt_injection": permanent}
            response = self.request(app, "PATCH", "/api/users/alice/config", json={"changes": {"memory": choices}})
            self.assertEqual(response.status_code, 200, response.text)
            features = service.settings("alice")["features"]
            self.assertEqual(features["temporary_memory_injection"], temporary)
            self.assertEqual(features["permanent_memory_injection"], permanent)
            self.assertTrue(features["tiered_memory_injection"])
            self.assertEqual(yaml.safe_load(path.read_text("utf-8"))["memory"], {
                "tiered_prompt_injection": False, "portrait_sources": ["seven_days"], **choices,
            })

    def test_memory_portrait_sources_user_opt_in_and_empty_scope(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text("{}", "utf-8")
        path = root / "users/alice/user_config.yaml"
        path.write_text("{}", "utf-8")
        service = WebRunService(root)
        app = create_app(service=service)

        def save(url, value):
            return self.request(app, "PATCH", url, json={"changes": {"memory": {"portrait_sources": value}}})

        url = "/api/users/alice/config"
        self.assertEqual(save("/api/global-config", ["permanent"]).status_code, 400)
        for bad in ("permanent", ["unknown"], [False], None):
            self.assertEqual(save(url, bad).status_code, 400)
            self.assertEqual(path.read_text("utf-8"), "{}")
        for valid in (["permanent"], []):
            response = save(url, valid)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(yaml.safe_load(path.read_text("utf-8"))["memory"]["portrait_sources"], valid)
            self.assertEqual(service.settings("alice")["provenance"]["memory.portrait_sources"], "user")

    def test_memory_category_api_rejects_wrong_scope_and_invalid_values(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text("{}", "utf-8")
        path = root / "users/alice/user_config.yaml"
        path.write_text("{}", "utf-8")
        app = create_app(service=WebRunService(root))
        for field in ("tiered_prompt_injection", "temporary_prompt_injection", "permanent_prompt_injection",
                      "important_prompt_injection"):
            response = self.request(app, "PATCH", "/api/global-config", json={
                "changes": {"memory": {field: True}},
            })
            self.assertEqual(response.status_code, 400, response.text)
            self.assertIn("仅支持用户配置", response.json()["error"]["message"])
            for invalid in ("false", 0, [], {}):
                with self.subTest(field=field, invalid=invalid):
                    response = self.request(app, "PATCH", "/api/users/alice/config", json={
                        "changes": {"memory": {field: invalid}},
                    })
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(path.read_text("utf-8"), "{}")

    def test_advanced_settings_persist_nested_values_and_nullable_memory_rules(self) -> None:
        from run.memory import memory_domain_rules, tier_rules
        _, root = self.make_root()
        (root / "config").mkdir()
        path = root / "config/global_config.yaml"
        path.write_text((Path(__file__).resolve().parents[2] / "config/global_config.yaml").read_text("utf-8"), "utf-8")
        app = create_app(service=WebRunService(root))
        changes = {
            "memory": {"profile": "work", "extraction_mode": "background",
                       "domain_rules": {"relation": {"upgrade_threshold": None}},
                       "tiers": {"seven_days": {"days": None, "upgrade_threshold": None}}},
            "agents": {"daily_memory_review_time": "03:15, 14:30", "important_memory_review_hours": 0.5},
            "history_summary": {"retry_delays_seconds": [2, 5], "max_attempts": 3},
            "media_assets": {"ttl_seconds": 180},
            "message": {"max_workers": 6},
            "tools": {"invalid_tool_arguments_retries": 8},
        }
        response = self.request(app, "PATCH", "/api/global-config", json={"changes": changes})
        self.assertEqual(response.status_code, 200, response.text)
        saved = yaml.safe_load(path.read_text("utf-8"))
        self.assertIsNone(saved["memory"]["domain_rules"]["relation"]["upgrade_threshold"])
        self.assertIsNone(saved["memory"]["tiers"]["seven_days"]["days"])
        self.assertEqual(saved["memory"]["tiers"]["seven_days"]["next"], "one_month")
        self.assertEqual(saved["history_summary"]["retry_delays_seconds"], [2, 5])
        self.assertEqual(saved["media_assets"]["ttl_seconds"], 180)
        self.assertEqual(saved["tools"]["invalid_tool_arguments_retries"], 8)
        self.assertEqual(tier_rules(saved)["seven_days"].days, None)
        saved["memory"]["profile"] = "companion"
        self.assertIsNone(memory_domain_rules(saved)["relation"]["upgrade_threshold"])
        self.assertEqual(saved["agents"]["token_limit"], 1000000)
        self.assertEqual(saved["agents"]["daily_memory_review_time"], "03:15, 14:30")

    def test_advanced_settings_reject_invalid_values_without_writing(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        path = root / "config/global_config.yaml"
        path.write_text("{}", "utf-8")
        app = create_app(service=WebRunService(root))
        cases = [
            {"memory": {"profile": "unknown"}},
            {"memory": {"extraction_mode": "unknown"}},
            {"memory": {"extraction_mode": "on_commit"}},
            {"memory": {"domain_rules": {"state": {"upgrade_threshold": 1}}}},
            {"memory": {"extraction_input_tokens": 12}},
            {"memory": {"domain_rules": {"relation": {"upgrade_threshold": -1}}}},
            {"agents": {"daily_memory_review_time": "24:01"}},
            {"agents": {"daily_memory_review_time": "03:15,"}},
            {"agents": {"important_memory_review_hours": 0.001}},
            *({"agent_runtime": {"default_timeout": value}} for value in (0, -1, 0.5, True, "1800", {})),
            {"history_summary": {"retry_delays_seconds": []}},
            {"history_summary": {"retry_delays_seconds": [1, "2"]}},
            {"message": {"max_workers": True}},
            {"message": {"max_workers": 1.5}},
            {"tools": {"enabled": "false"}},
            *({"tools": {"invalid_tool_arguments_retries": value}} for value in (-1, 9, 1.5, True, "4")),
            {"runtime_host": {"enable_background_scheduler": 1}},
            {"provider_security": {"allowed_hosts": ["https://example.com/path"]}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                response = self.request(app, "PATCH", "/api/global-config", json={"changes": changes})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(path.read_text("utf-8"), "{}")

    def test_user_memory_profile_and_plugin_permissions_preserve_user_scope(self) -> None:
        from run.memory import memory_profile
        _, root = self.make_root()
        (root / "config").mkdir()
        global_path = root / "config/global_config.yaml"
        global_path.write_text("memory:\n  profile: companion\n", "utf-8")
        app = create_app(service=WebRunService(root))
        for changes in (
            {"memory": {"profile": "work"}, "plugins": {"permissions": ["read"]}},
            {"plugins": {"permissions": []}},
        ):
            response = self.request(app, "PATCH", "/api/users/alice/config", json={"changes": changes})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(memory_profile(load_config("alice", root)), "work")
        self.assertEqual(memory_profile(load_config("bob", root)), "companion")
        self.assertEqual(load_config("alice", root)["plugins"]["permissions"], [])
        response = self.request(app, "PATCH", "/api/users/alice/config", json={"changes": {"memory": {"profile": None}}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(memory_profile(load_config("alice", root)), "companion")
        before = (root / "users/alice/user_config.yaml").read_bytes()
        for changes in ({"plugins": {"permissions": ["admin"]}}, {"provider_security": {"allowed_hosts": ["example.com"]}}):
            response = self.request(app, "PATCH", "/api/users/alice/config", json={"changes": changes})
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual((root / "users/alice/user_config.yaml").read_bytes(), before)
        self.assertEqual(global_path.read_text("utf-8"), "memory:\n  profile: companion\n")

    def make_root(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "users" / "alice" / "history").mkdir(parents=True)
        (root / "users" / "bob" / "history").mkdir(parents=True)
        return temporary, root

    def parse_sse(self, text: str) -> list[tuple[str, dict[str, Any]]]:
        parsed = []
        for block in text.strip().split("\n\n"):
            lines = block.splitlines()
            event = lines[0].removeprefix("event: ")
            data = json.loads(lines[1].removeprefix("data: "))
            parsed.append((event, data))
        return parsed

    def test_legacy_runtime_redirect_and_unrestricted_host_visibility(self) -> None:
        config = WebAuthConfig.from_env({"WEB_ALLOWED_HOSTS": "*"})
        app = create_app(service=require_present(FakeService()), auth_config=config)
        response = self.request(app, "GET", "/runtime?user=alice&session=current")
        self.assertEqual(response.status_code, 308)
        self.assertEqual(response.headers["location"], "/agents?user=alice&session=current")
        self.assertTrue(self.request(app, "GET", "/api/health").json()["unrestricted_host"])
        self.assertTrue(config.public_summary()["unrestricted_host"])

    def test_health_does_not_touch_run_provider(self) -> None:
        fake = FakeService()
        response = self.request(create_app(service=require_present(fake)), "GET", "/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertIsNone(fake.cancel_event)

    def test_version_endpoint_returns_sanitized_read_only_manifest(self) -> None:
        _, root = self.make_root()
        (root / "version.json").write_text(
            json.dumps(
                {
                    "name": "kemo-agent",
                    "version": "0.2.0",
                    "schema_version": 1,
                    "compatibility": {
                        "kemo-adapter-api": "0.8.2",
                        "private-gateway-note": "must not leak either",
                    },
                    "private_note": "must not leak",
                    "components": {
                        "web": {
                            "version": "0.2.1",
                            "description": "Web 前端+后端",
                            "secret": "hidden",
                        },
                        "core": {"version": "0.2.0", "description": "核心引擎"},
                    },
                },
                ensure_ascii=False,
            ),
            "utf-8",
        )
        response = self.request(
            create_app(root=root, service=WebRunService(root)),
            "GET",
            "/api/version",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["version"], "0.2.0")
        self.assertEqual(response.json()["schema_version"], 1)
        self.assertEqual(
            response.json()["compatibility"],
            {"kemo-adapter-api": "0.8.2"},
        )
        self.assertTrue(response.json()["read_only"])
        self.assertEqual(
            [item["id"] for item in response.json()["components"]],
            ["core", "web"],
        )
        self.assertNotIn("must not leak", response.text)
        self.assertNotIn("hidden", response.text)
        self.assertNotIn("must not leak either", response.text)

    def test_version_check_reports_remote_updates_without_changing_files(self) -> None:
        _, root = self.make_root()
        local = {
            "name": "kemo-agent",
            "version": "0.2.0",
            "schema_version": 1,
            "components": {
                "core": {"version": "0.2.0", "description": "核心引擎"},
                "agents": {"version": "0.2.0", "description": "子代理系统"},
                "plugins": {"version": "0.2.0", "description": "工具插件生态"},
                "web": {"version": "0.2.0", "description": "Web 前端+后端"},
            },
        }
        remote = copy.deepcopy(local)
        remote["version"] = "0.3.0"
        remote["components"]["core"]["version"] = "0.3.0"
        remote["components"]["web"]["version"] = "0.3.0"
        (root / "version.json").write_text(
            json.dumps(local, ensure_ascii=False), "utf-8"
        )
        fetches: list[tuple[str, float]] = []

        def fetcher(url: str, timeout: float) -> dict[str, Any]:
            fetches.append((url, timeout))
            return remote

        service = WebRunService(root, version_manifest_fetcher=fetcher)
        app = create_app(root=root, service=service)
        response = self.request(app, "GET", "/api/version/check")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "update_available")
        self.assertEqual(payload["local_version"], "0.2.0")
        self.assertEqual(payload["remote_version"], "0.3.0")
        self.assertTrue(payload["read_only"])
        self.assertEqual(
            payload["commands"]["all"],
            f"{'python' if os.name == 'nt' else 'python3'} update.py --module all",
        )
        self.assertEqual(
            [
                item["id"]
                for item in payload["components"]
                if item["status"] == "update_available"
            ],
            ["core", "web"],
        )
        self.assertEqual(len(fetches), 1)
        self.assertEqual(json.loads((root / "version.json").read_text("utf-8")), local)

        cached = self.request(app, "GET", "/api/version/check")
        self.assertEqual(cached.status_code, 200, cached.text)
        self.assertEqual(len(fetches), 1)
        refreshed = self.request(app, "GET", "/api/version/check?refresh=true")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(len(fetches), 2)

    def test_version_check_does_not_recommend_an_update_the_installer_will_refuse(self) -> None:
        _, root = self.make_root()
        local = {"version": "1.0.0", "components": {
            name: {"version": "1.0.0"} for name in ("core", "agents", "plugins", "web")
        }}
        (root / "version.json").write_text(json.dumps(local), "utf-8")
        remote = copy.deepcopy(local)
        remote["version"] = "1.1.0"
        remote["components"]["web"]["version"] = "0.9.0"
        service = WebRunService(root, version_manifest_fetcher=lambda *_: remote)
        result = service.version_check()
        self.assertEqual(result["status"], "update_available")
        self.assertTrue(result["root_update_available"])
        self.assertEqual(result["commands"]["recommended"], result["commands"]["check"])
        self.assertIn("--check", result["commands"]["recommended"])
        (root / ".kemo-install.json").write_text('{"install_kind":"docker"}', "utf-8")
        remote["version"] = local["version"]
        remote["components"]["core"]["version"] = "1.1.0"
        managed = service.version_check(refresh=True)
        self.assertFalse(managed["root_update_available"])
        self.assertEqual(managed["status"], "update_available")
        self.assertNotIn("commands", managed)
        self.assertTrue(managed["managed_install"])

    def test_version_check_reports_invalid_remote_manifest_as_failure(self) -> None:
        _, root = self.make_root()
        manifest = {
            "name": "kemo-agent",
            "version": "0.2.0",
            "schema_version": 1,
            "components": {
                component: {"version": "0.2.0", "description": component}
                for component in ("core", "agents", "plugins", "web")
            },
        }
        (root / "version.json").write_text(json.dumps(manifest), "utf-8")
        service = WebRunService(
            root,
            version_manifest_fetcher=lambda _url, _timeout: {
                "version": "not-a-version"
            },
        )
        response = self.request(
            create_app(root=root, service=service),
            "GET",
            "/api/version/check",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "check_failed")
        self.assertEqual(response.json()["error"]["code"], "invalid_version_manifest")

    def test_restart_endpoint_launches_detached_helper_for_requested_port(self) -> None:
        _, root = self.make_root()
        app = create_app(root=root, service=require_present(FakeService()))
        with patch("web.app._spawn_restart_helper", return_value=4321) as launcher:
            response = self.request(
                app,
                "POST",
                "/api/system/restart",
                json={"port": 1360},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {"ok": True, "port": 1360, "helper_pid": 4321}
        )
        launcher.assert_called_once_with(root.resolve(), 1360)

    def test_restart_endpoint_rejects_invalid_port_and_active_chat(self) -> None:
        invalid = self.request(
            create_app(service=require_present(FakeService())),
            "POST",
            "/api/system/restart",
            json={"port": 0},
        )
        self.assertEqual(invalid.status_code, 400)

        class ActiveService(FakeService):
            def has_active_runs(self) -> bool:
                return True

        active_app = create_app(service=require_present(ActiveService()))
        with patch("web.app._spawn_restart_helper", return_value=4321) as launcher:
            active = self.request(
                active_app,
                "POST",
                "/api/system/restart",
                json={"port": 1360},
            )
            self.assertEqual(active.status_code, 409)
            self.assertEqual(active.json()["error"]["code"], "conflict")
            launcher.assert_not_called()

            forced = self.request(
                active_app,
                "POST",
                "/api/system/restart",
                json={"port": 1360, "force": True},
            )
        self.assertEqual(forced.status_code, 200, forced.text)
        self.assertEqual(forced.json(), {"ok": True, "port": 1360, "helper_pid": 4321})
        launcher.assert_called_once()

    def test_agents_expose_runtime_details_and_only_delete_user_layer(self) -> None:
        _, root = self.make_root()
        create_user_agent_package(
            root,
            "bob",
            {
                "name": "builtin_agent",
                "version": "2.1.0",
                "description": "global runtime agent",
                "instruction": "Apply the global agent rules.",
                "trigger_condition": "上下文达到全局阈值时",
            },
        )
        (root / "agents").mkdir()
        (root / "users" / "bob" / "agents" / "builtin_agent").replace(
            root / "agents" / "builtin_agent"
        )
        create_user_agent_package(
            root,
            "alice",
            {
                "name": "custom_agent",
                "version": "1.4.0",
                "description": "user runtime agent",
                "instruction": "Apply the user agent rules.",
                "trigger_condition": "用户明确指定 custom_agent 时",
            },
        )
        app = create_app(service=WebRunService(root))

        response = self.request(app, "GET", "/api/users/alice/agents")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(
            payload["summary"], {"total": 2, "enabled": 2, "global": 1, "user": 1}
        )
        user_agent = next(
            item for item in payload["agents"] if item["name"] == "custom_agent"
        )
        self.assertEqual(user_agent["version"], "1.4.0")
        self.assertEqual(user_agent["trigger"], "用户明确指定 custom_agent 时")
        self.assertIn("Apply the user agent rules.", user_agent["rules"])
        self.assertEqual(user_agent["executor"], "builtin:llm")

        rejected = self.request(app, "DELETE", "/api/users/alice/agents/builtin_agent")
        self.assertEqual(rejected.status_code, 404, rejected.text)
        self.assertTrue((root / "agents" / "builtin_agent").is_dir())

        deleted = self.request(app, "DELETE", "/api/users/alice/agents/custom_agent")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        self.assertFalse(
            (root / "users" / "alice" / "agents" / "custom_agent").exists()
        )
        self.assertEqual(
            self.request(
                app, "DELETE", "/api/users/alice/agents/custom_agent"
            ).status_code,
            404,
        )

    def test_skill_registry_management_respects_category_permissions_and_whitelists(
        self,
    ) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {"schema_version": 1, "tools": {"enabled": True, "timeout": 30}}
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": {"whitelist": []},
                    "skills": {"shared_whitelist": []},
                }
            ),
            "utf-8",
        )
        plugin = root / "plugins" / "clock"
        plugin.mkdir(parents=True)
        manifest = {
            "name": "clock",
            "description": "读取当前时间",
            "input_schema": {"type": "object", "properties": {}},
            "version": "1.0.0",
            "enabled": True,
            "entrypoint": "tool.py:run",
        }
        (plugin / 'SKILL.md').write_text('# clock\n\n读取当前时间。\n\n', 'utf-8')
        (plugin / 'plugin.yaml').write_text(json.dumps(manifest, ensure_ascii=False), 'utf-8')
        (plugin / "tool.py").write_text(
            "def run(*, context):\n    return {'ok': True}\n", "utf-8"
        )

        shared_root = root / "skills"
        shared_root.mkdir()
        (shared_root / "register.py").write_text(
            "from pathlib import Path\n\ndef register(registry):\n    registry.add_skills('shared', Path(__file__).resolve().parent)\n",
            "utf-8",
        )
        shared = shared_root / "observer"
        shared.mkdir()
        (shared / "SKILL.md").write_text("# observer\n\n共享观察技能。\n", "utf-8")

        agent_skill = (
            root / "users" / "alice" / "user_skills" / "agent_create" / "generated"
        )
        agent_skill.mkdir(parents=True)
        (agent_skill / "SKILL.md").write_text(
            "# generated\n\n智能体生成技能。\n", "utf-8"
        )
        user_skill = root / "users" / "alice" / "user_skills" / "user_create" / "manual"
        user_skill.mkdir(parents=True)
        (user_skill / "SKILL.md").write_text("# manual\n\n用户自建技能。\n", "utf-8")

        app = create_app(service=WebRunService(root))
        listed = self.request(app, "GET", "/api/users/alice/skills")
        self.assertEqual(listed.status_code, 200, listed.text)
        payload = listed.json()
        self.assertEqual(payload["catalog_summary"]["total"], 4)
        self.assertEqual(
            {item["category"] for item in payload["items"]},
            {"builtin", "shared", "agent_generated", "user_created"},
        )

        preview = self.request(
            app,
            "GET",
            "/api/users/alice/skills/builtin/document?name=clock",
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn("读取当前时间", preview.json()["content"])
        for category, skill_name, skill_root in (
            ("builtin", "clock", plugin),
            ("shared", "observer", shared),
            ("agent_generated", "agent_create/generated", agent_skill),
            ("user_created", "user_create/manual", user_skill),
        ):
            with self.subTest(category=category):
                document = self.request(
                    app, "GET",
                    f"/api/users/alice/skills/{category}/document?name={skill_name}",
                )
                self.assertEqual(document.status_code, 200, document.text)
                self.assertEqual(
                    document.json()["content"],
                    (skill_root / "SKILL.md").read_text("utf-8"),
                )
                self.assertEqual(
                    document.json()["editable"],
                    category in ("agent_generated", "user_created"),
                )
        archive = self.request(
            app,
            "GET",
            "/api/users/alice/skills/builtin/download?name=clock",
        )
        self.assertEqual(archive.status_code, 200, archive.text)
        self.assertTrue(archive.content.startswith(b"PK"))

        disabled = self.request(
            app,
            "PATCH",
            "/api/users/alice/skills/builtin/enabled?name=clock",
            json={"enabled": False},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        stored = yaml.safe_load(
            (root / "users" / "alice" / "user_config.yaml").read_text("utf-8")
        )
        self.assertEqual(stored["plugins"]["whitelist"], ["__kemo_none__"])
        refreshed = self.request(app, "GET", "/api/users/alice/skills").json()
        self.assertFalse(
            next(item for item in refreshed["items"] if item["id"] == "builtin:clock")[
                "enabled"
            ]
        )

        updated = self.request(
            app,
            "PUT",
            "/api/users/alice/skills/user_created/document?name=user_create%2Fmanual",
            json={"content": "# manual\n\n更新后的技能正文。\n"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertIn("更新后的技能正文", (user_skill / "SKILL.md").read_text("utf-8"))
        rejected = self.request(
            app,
            "DELETE",
            "/api/users/alice/skills/builtin?name=clock",
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        deleted = self.request(
            app,
            "DELETE",
            "/api/users/alice/skills/user_created?name=user_create%2Fmanual",
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertFalse(user_skill.exists())

    def test_user_skill_zip_upload_installs_nested_packages_with_all_internal_files(
        self,
    ) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1}), "utf-8"
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"schema_version": 1}), "utf-8"
        )
        app = create_app(service=WebRunService(root))
        archive = self.skill_zip(
            {
                "outer/alpha/skill.md": "# Alpha skill\n\n第一个技能。\n",
                "outer/alpha/tools/run.py": "print('alpha')\n",
                "outer/alpha/assets/prompt.txt": "resource",
                "another/beta/SKILL.md": "# Beta skill\n\n第二个技能。\n",
                "another/beta/scripts/build.sh": "echo beta\n",
            }
        )

        response = self.request(
            app,
            "POST",
            "/api/users/alice/skills/user-created/upload",
            files={"file": ("skills.zip", archive, "application/zip")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["category"], "user_created")
        self.assertEqual(payload["count"], 2)
        self.assertEqual(
            {item["name"] for item in payload["installed"]},
            {"user_create/alpha", "user_create/beta"},
        )
        destination = root / "users" / "alice" / "user_skills" / "user_create"
        self.assertTrue((destination / "alpha" / "SKILL.md").is_file())
        self.assertIn(
            "SKILL.md", {path.name for path in (destination / "alpha").iterdir()}
        )
        self.assertEqual(
            (destination / "alpha" / "tools" / "run.py").read_text("utf-8"),
            "print('alpha')\n",
        )
        self.assertEqual(
            (destination / "alpha" / "assets" / "prompt.txt").read_text("utf-8"),
            "resource",
        )
        listed = self.request(app, "GET", "/api/users/alice/skills").json()
        user_names = {
            item["name"]
            for item in listed["items"]
            if item["category"] == "user_created"
        }
        self.assertEqual(user_names, {"user_create/alpha", "user_create/beta"})

    def test_user_skill_zip_upload_rejects_invalid_archives_without_partial_install(
        self,
    ) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        app = create_app(service=service)
        endpoint = "/api/users/alice/skills/user-created/upload"

        not_zip = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("skill.zip", b"not-a-zip", "application/zip")},
        )
        self.assertEqual(not_zip.status_code, 400, not_zip.text)
        wrong_extension = self.request(
            app,
            "POST",
            endpoint,
            files={
                "file": (
                    "skill.tar",
                    self.skill_zip({"x/SKILL.md": "# X"}),
                    "application/zip",
                )
            },
        )
        self.assertEqual(wrong_extension.status_code, 400, wrong_extension.text)
        missing_manifest = self.request(
            app,
            "POST",
            endpoint,
            files={
                "file": (
                    "skill.zip",
                    self.skill_zip({"x/readme.md": "# X"}),
                    "application/zip",
                )
            },
        )
        self.assertEqual(missing_manifest.status_code, 400, missing_manifest.text)
        traversal = self.request(
            app,
            "POST",
            endpoint,
            files={
                "file": (
                    "skill.zip",
                    self.skill_zip({"../escape/SKILL.md": "# Escape"}),
                    "application/zip",
                )
            },
        )
        self.assertEqual(traversal.status_code, 400, traversal.text)
        self.assertFalse((root / "escape").exists())

        invalid_manifest = self.request(
            app,
            "POST",
            endpoint,
            files={
                "file": (
                    "skill.zip",
                    self.skill_zip(
                        {
                            "good/SKILL.md": "# Good\n",
                            "bad/SKILL.md": "missing level-one title\n",
                        }
                    ),
                    "application/zip",
                )
            },
        )
        self.assertEqual(invalid_manifest.status_code, 400, invalid_manifest.text)
        destination = root / "users" / "alice" / "user_skills" / "user_create"
        self.assertFalse((destination / "good").exists())
        self.assertFalse((destination / "bad").exists())

    def test_user_skill_zip_upload_conflict_does_not_overwrite_or_install_siblings(
        self,
    ) -> None:
        _, root = self.make_root()
        destination = root / "users" / "alice" / "user_skills" / "user_create"
        existing = destination / "existing"
        existing.mkdir(parents=True)
        original = "# Existing\n\n原始内容。\n"
        (existing / "SKILL.md").write_text(original, "utf-8")
        app = create_app(service=WebRunService(root))
        archive = self.skill_zip(
            {
                "upload/new-skill/SKILL.md": "# New skill\n",
                "upload/existing/SKILL.md": "# Replacement\n",
            }
        )

        response = self.request(
            app,
            "POST",
            "/api/users/alice/skills/user-created/upload",
            files={"file": ("skills.zip", archive, "application/zip")},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual((existing / "SKILL.md").read_text("utf-8"), original)
        self.assertFalse((destination / "new-skill").exists())

    def test_auth_config_rejects_partial_password_and_generates_session_secret(
        self,
    ) -> None:
        with self.assertRaisesRegex(WebAuthConfigError, "必须同时配置"):
            WebAuthConfig(username="alice")
        generated = WebAuthConfig(access_token="token")
        another = WebAuthConfig(access_token="token")
        self.assertEqual(len(generated.session_secret), 64)
        self.assertNotEqual(generated.session_secret, another.session_secret)
        disabled = WebAuthConfig()
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.public_summary()["enabled"], False)
        unlimited = WebAuthConfig.from_env({"WEB_AUTH_IP_MAX_FAILURES": ""})
        self.assertEqual(unlimited.ip_max_failures, 0)
        limited = WebAuthConfig.from_env(
            {
                "WEB_AUTH_IP_MAX_FAILURES": "5",
                "WEB_AUTH_IP_WINDOW_SECONDS": "600",
                "WEB_AUTH_IP_LOCK_SECONDS": "900",
                "WEB_AUTH_TRUSTED_PROXIES": "127.0.0.1,10.0.0.0/8",
            }
        )
        self.assertEqual(limited.ip_max_failures, 5)
        self.assertTrue(limited.public_summary()["ip_rate_limit_enabled"])
        self.assertTrue(WebAuthConfig.from_env({"WEB_SESSION_COOKIE_SECURE": "true"}).cookie_secure)
        self.assertFalse(WebAuthConfig.from_env({"WEB_SESSION_COOKIE_SECURE": "false"}).cookie_secure)
        with self.assertRaisesRegex(WebAuthConfigError, "必须是整数"):
            WebAuthConfig.from_env({"WEB_AUTH_IP_MAX_FAILURES": "five"})
        with self.assertRaisesRegex(WebAuthConfigError, "true/false"):
            WebAuthConfig.from_env({"WEB_SESSION_COOKIE_SECURE": "sometimes"})
        with self.assertRaisesRegex(WebAuthConfigError, "无效 IP"):
            WebAuthConfig.from_env({"WEB_AUTH_TRUSTED_PROXIES": "not-an-ip"})

    def test_client_ip_only_trusts_forwarded_header_from_configured_proxy(self) -> None:
        self.assertEqual(
            resolve_client_ip("203.0.113.9", "198.51.100.8", ("127.0.0.1",)),
            "203.0.113.9",
        )
        self.assertEqual(
            resolve_client_ip("127.0.0.1", "198.51.100.8", ("127.0.0.1",)),
            "198.51.100.8",
        )

    def test_secure_cookie_flag_is_applied_only_when_explicitly_enabled(self) -> None:
        app = create_app(
            service=require_present(FakeService()),
            auth_config=WebAuthConfig(
                access_token="token-secret",
                session_secret="session-secret",
                cookie_secure=True,
            ),
        )

        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="https://localhost") as client:
                return await client.post("/api/auth/token", json={"token": "token-secret"})

        response = asyncio.run(invoke())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("secure", response.headers["set-cookie"].casefold())
        self.assertEqual(
            resolve_client_ip(
                "127.0.0.1",
                "198.51.100.8, 10.0.0.2",
                ("127.0.0.1", "10.0.0.0/8"),
            ),
            "198.51.100.8",
        )

    def test_token_and_password_auth_protect_business_api_and_persist_session(
        self,
    ) -> None:
        fake = FakeService()
        config = WebAuthConfig(
            access_token="token-secret",
            username="alice",
            password="password-secret",
            session_secret="session-secret",
            cookie_name="kemo_test_session",
        )
        app = create_app(service=require_present(fake), auth_config=config)

        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                status = await client.get("/api/auth/status")
                health = await client.get("/api/health")
                denied = await client.get("/api/users")
                denied_chat = await client.post(
                    "/api/chat",
                    json={"user": "alice", "session_id": "s1", "prompt": "hello"},
                )
                header_only = await client.get(
                    "/api/users",
                    headers={"Authorization": "Bearer token-secret"},
                )
                wrong = await client.post("/api/auth/token", json={"token": "wrong"})
                password_before_token = await client.post(
                    "/api/auth/login",
                    json={"username": "alice", "password": "password-secret"},
                )
                token_step = await client.post(
                    "/api/auth/token", json={"token": "token-secret"}
                )
                denied_after_token = await client.get("/api/users")
                login = await client.post(
                    "/api/auth/login",
                    json={"username": "alice", "password": "password-secret"},
                )
                allowed = await client.get("/api/users")
                settings = await client.get("/api/users/alice/settings")
                refreshed = await client.get("/api/auth/status")
                logout = await client.post("/api/auth/logout")
                denied_again = await client.get("/api/users")
                token_step_again = await client.post(
                    "/api/auth/token", json={"token": "token-secret"}
                )
                login_again = await client.post(
                    "/api/auth/login",
                    json={"username": "alice", "password": "password-secret"},
                )
                allowed_by_password = await client.get("/api/users")
                return {
                    "status": status,
                    "health": health,
                    "denied": denied,
                    "denied_chat": denied_chat,
                    "header_only": header_only,
                    "wrong": wrong,
                    "password_before_token": password_before_token,
                    "token_step": token_step,
                    "denied_after_token": denied_after_token,
                    "allowed": allowed,
                    "settings": settings,
                    "refreshed": refreshed,
                    "logout": logout,
                    "denied_again": denied_again,
                    "login": login,
                    "token_step_again": token_step_again,
                    "login_again": login_again,
                    "allowed_by_password": allowed_by_password,
                }

        result = asyncio.run(invoke())
        self.assertEqual(result["status"].status_code, 200)
        self.assertFalse(result["status"].json()["authenticated"])
        self.assertEqual(result["health"].status_code, 200)
        self.assertEqual(result["denied"].status_code, 401)
        self.assertEqual(
            result["denied"].json()["error"]["code"], "authentication_required"
        )
        self.assertEqual(result["denied_chat"].status_code, 401)
        self.assertTrue(
            result["denied_chat"].headers["content-type"].startswith("application/json")
        )
        self.assertIsNone(fake.cancel_event)
        self.assertEqual(result["header_only"].status_code, 401)
        self.assertEqual(result["wrong"].status_code, 401)
        self.assertEqual(result["password_before_token"].status_code, 409)
        self.assertEqual(result["token_step"].status_code, 200)
        self.assertFalse(result["token_step"].json()["authenticated"])
        self.assertEqual(result["token_step"].json()["stage"], "password")
        self.assertEqual(result["denied_after_token"].status_code, 401)
        self.assertEqual(result["login"].status_code, 200)
        self.assertTrue(result["login"].json()["authenticated"])
        cookie = result["token_step"].headers["set-cookie"]
        self.assertIn("kemo_test_session=", cookie)
        self.assertIn("httponly", cookie.lower())
        self.assertIn("samesite=lax", cookie.lower())
        self.assertIn("max-age=7200", cookie.lower())
        self.assertEqual(result["allowed"].status_code, 200)
        self.assertTrue(result["settings"].json()["authentication"]["enabled"])
        for secret in ("token-secret", "password-secret", "session-secret"):
            self.assertNotIn(secret, result["settings"].text)
        self.assertTrue(result["refreshed"].json()["authenticated"])
        self.assertEqual(result["logout"].status_code, 200)
        self.assertEqual(result["denied_again"].status_code, 401)
        self.assertEqual(result["token_step_again"].status_code, 200)
        self.assertEqual(result["login_again"].status_code, 200)
        self.assertEqual(result["allowed_by_password"].status_code, 200)

    def test_password_only_authentication_establishes_full_session(self) -> None:
        app = create_app(
            service=require_present(FakeService()),
            auth_config=WebAuthConfig(
                username="alice",
                password="password-secret",
                session_secret="session-secret",
            ),
        )

        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                status = await client.get("/api/auth/status")
                login = await client.post(
                    "/api/auth/login",
                    json={"username": "alice", "password": "password-secret"},
                )
                allowed = await client.get("/api/users")
                return status, login, allowed

        status, login, allowed = asyncio.run(invoke())
        self.assertEqual(status.json()["stage"], "password")
        self.assertFalse(status.json()["requires_both"])
        self.assertTrue(login.json()["authenticated"])
        self.assertEqual(login.json()["stage"], "authenticated")
        self.assertEqual(allowed.status_code, 200)

    def test_authentication_failures_are_limited_per_ip_and_stage(self) -> None:
        app = create_app(
            service=require_present(FakeService()),
            auth_config=WebAuthConfig(
                access_token="token-secret",
                session_secret="session-secret",
                ip_max_failures=2,
                ip_window_seconds=60,
                ip_lock_seconds=30,
            ),
        )

        async def invoke():
            first_transport = httpx.ASGITransport(
                app=app,
                raise_app_exceptions=False,
                client=("198.51.100.10", 1234),
            )
            second_transport = httpx.ASGITransport(
                app=app,
                raise_app_exceptions=False,
                client=("198.51.100.11", 1234),
            )
            async with httpx.AsyncClient(
                transport=first_transport, base_url="http://localhost"
            ) as first:
                first_failure = await first.post(
                    "/api/auth/token", json={"token": "wrong"}
                )
                locked = await first.post("/api/auth/token", json={"token": "wrong"})
                blocked_correct = await first.post(
                    "/api/auth/token", json={"token": "token-secret"}
                )
            async with httpx.AsyncClient(
                transport=second_transport, base_url="http://localhost"
            ) as second:
                other_ip = await second.post(
                    "/api/auth/token", json={"token": "token-secret"}
                )
            return first_failure, locked, blocked_correct, other_ip

        first_failure, locked, blocked_correct, other_ip = asyncio.run(invoke())
        self.assertEqual(first_failure.status_code, 401)
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(locked.json()["error"]["code"], "auth_rate_limited")
        self.assertEqual(locked.headers["retry-after"], "30")
        self.assertEqual(blocked_correct.status_code, 429)
        self.assertEqual(other_ip.status_code, 200)

    def test_user_config_api_is_redacted_and_read_only(self) -> None:
        _, root = self.make_root()
        user_config_path = root / "users" / "alice" / "user_config.yaml"
        user_config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "kemo",
                        "base_url": "http://127.0.0.1:8741",
                        "model": "old-model",
                        "api_key": "disk-secret",
                        "stream": False,
                    },
                }
            ),
            "utf-8",
        )
        original = user_config_path.read_bytes()
        app = create_app(
            service=WebRunService(root),
            auth_config=WebAuthConfig(access_token="view-token"),
        )

        async def invoke():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                denied = await client.get("/api/users/alice/config/full")
                await client.post("/api/auth/token", json={"token": "view-token"})
                loaded = await client.get("/api/users/alice/config/full")
                blocked = await client.put(
                    "/api/users/alice/config",
                    json={"config": {"schema_version": 1}},
                )
                return denied, loaded, blocked

        denied, loaded, blocked = asyncio.run(invoke())
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(loaded.status_code, 200)
        self.assertEqual(loaded.json()["config"]["provider"]["api_key"], "***")
        self.assertNotIn("disk-secret", loaded.text)
        self.assertEqual(
            set(loaded.json()),
            {"user", "config", "redacted_paths"},
        )
        self.assertEqual(blocked.status_code, 405)
        self.assertEqual(user_config_path.read_bytes(), original)

    def test_cookie_names_isolate_web_instances(self) -> None:
        first = create_app(
            service=require_present(FakeService()),
            auth_config=WebAuthConfig(
                access_token="token",
                session_secret="shared-secret",
                cookie_name="instance_one",
            ),
        )
        second = create_app(
            service=require_present(FakeService()),
            auth_config=WebAuthConfig(
                access_token="token",
                session_secret="shared-secret",
                cookie_name="instance_two",
            ),
        )

        async def invoke():
            first_transport = httpx.ASGITransport(app=first, raise_app_exceptions=False)
            second_transport = httpx.ASGITransport(
                app=second, raise_app_exceptions=False
            )
            async with httpx.AsyncClient(
                transport=first_transport, base_url="http://localhost"
            ) as first_client:
                login = await first_client.post(
                    "/api/auth/token", json={"token": "token"}
                )
                cookie = first_client.cookies.get("instance_one")
            async with httpx.AsyncClient(
                transport=second_transport, base_url="http://localhost"
            ) as second_client:
                second_client.cookies.set("instance_one", require_present(cookie), domain="test.local")
                denied = await second_client.get("/api/users")
            return login, denied

        login, denied = asyncio.run(invoke())
        self.assertEqual(login.status_code, 200)
        self.assertEqual(denied.status_code, 401)

    def test_frontend_dist_and_spa_routes_are_served(self) -> None:
        _, root = self.make_root()
        dist = root / "web" / "frontend" / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text(
            "<!doctype html><html><body><div id='root'>kemo UI</div></body></html>",
            "utf-8",
        )
        (dist / "assets" / "app.js").write_text("window.KEMO = true", "utf-8")
        (dist / "kemo-agent.jpg").write_bytes(b"kemo-image")
        app = create_app(root=root, service=require_present(FakeService()))

        home = self.request(app, "GET", "/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("text/html", home.headers["content-type"])
        self.assertIn("kemo UI", home.text)
        self.assertEqual(
            home.headers["cache-control"],
            "no-store, no-cache, must-revalidate",
        )

        tasks = self.request(app, "GET", "/tasks?user=alice")
        self.assertEqual(tasks.status_code, 200)
        self.assertIn("kemo UI", tasks.text)
        self.assertEqual(
            tasks.headers["cache-control"],
            "no-store, no-cache, must-revalidate",
        )

        asset = self.request(app, "GET", "/assets/app.js")
        self.assertEqual(asset.status_code, 200)
        self.assertIn("text/javascript", asset.headers["content-type"])
        self.assertEqual(asset.text, "window.KEMO = true")
        self.assertEqual(
            asset.headers["cache-control"],
            "public, max-age=31536000, immutable",
        )
        image = self.request(app, "GET", "/kemo-agent.jpg")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.content, b"kemo-image")
        self.assertEqual(image.headers["cache-control"], "no-cache")

        missing_api = self.request(app, "GET", "/api/does-not-exist")
        self.assertEqual(missing_api.status_code, 404)
        self.assertEqual(missing_api.headers["content-type"], "application/json")
        self.assertEqual(missing_api.json()["error"]["code"], "not_found")

    def test_frontend_serves_license_index_and_unmodified_plain_text(self) -> None:
        _, root = self.make_root()
        dist = root / "web" / "frontend" / "dist"
        licenses = dist / "licenses"
        licenses.mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html>", "utf-8")
        (licenses / "manifest.json").write_text('{"schema_version": 1}', "utf-8")
        text = "Copyright Example\n\n<example>literal text</example>\n"
        (licenses / "project-license.txt").write_bytes(text.encode("utf-8"))
        app = create_app(root=root, service=require_present(FakeService()))

        index = self.request(app, "GET", "/licenses/manifest.json")
        self.assertEqual(index.status_code, 200)
        self.assertEqual(index.headers["content-type"], "application/json")
        self.assertEqual(index.json(), {"schema_version": 1})
        self.assertEqual(index.headers["cache-control"], "no-cache")
        body = self.request(app, "GET", "/licenses/project-license.txt")
        self.assertEqual(body.status_code, 200)
        self.assertTrue(body.headers["content-type"].startswith("text/plain"))
        self.assertEqual(body.text, text)

    def test_frontend_reports_when_build_is_missing(self) -> None:
        _, root = self.make_root()
        response = self.request(
            create_app(root=root, service=require_present(FakeService())),
            "GET",
            "/",
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "ui_not_built")

    def test_users_sessions_and_history_use_real_service(self):
        _, root = self.make_root()
        upload = root / "users/alice/file_upload/history-note.txt"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"history attachment")
        service = WebRunService(root)
        attachment = history_attachment_descriptors(service.require_uploaded_files("alice", ["history-note.txt"]))[0]
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text('{}')
        store = CardStore(root, "alice")
        reserve_session(root, "alice", "web", "s1")
        integration = IntegrationStore(store, "web", "s1", "history_test")
        integration.start()
        store.append("web", "s1", integration.id, "user_text", {"text": "hello", "attachments": [attachment]}, level="initial")
        execution, _ = integration.register_tool("call-1", {"name": "clock", "arguments": {"zone": "local"}})
        integration.tool_result(execution["execution_id"], {"ok": True, "result": "x" * 5200}, status="completed", duration_ms=12)
        integration.request_started()
        integration.request_finished(accepted_seq=store.snapshot("web", "s1").last_seq)
        integration.finish("completed", final_payload={"text": "world", "reasoning": "inspect first"})
        app = create_app(service=service)
        self.assertEqual([u["name"] for u in self.request(app, "GET", "/api/users").json()["users"]], ["alice", "bob"])
        self.assertEqual(self.request(app, "GET", "/api/users/alice/sessions").json()["sessions"][0]["session_id"], "s1")
        history = self.request(app, "GET", "/api/users/alice/sessions/s1/history").json()
        self.assertEqual(history["engine"], "cardstream")
        self.assertEqual(len(history["messages"]), 2)
        self.assertTrue(history["messages"][0]["attachments"][0]["available"])
        self.assertNotIn("path", history["messages"][0]["attachments"][0])
        trace = history["integration_traces"][0]
        self.assertEqual(trace["reasoning"], "inspect first")
        self.assertEqual(trace["tools"][0]["call_id"], "call-1")
        self.assertEqual(trace["tools"][0]["status"], "success")
        self.assertIn("x" * 5200, trace["tools"][0]["result_text"])
        self.assertFalse(trace["tools"][0]["result_truncated"])
        upload.unlink()
        self.assertFalse(service.history("alice", "s1")["messages"][0]["attachments"][0]["available"])

    def test_history_replays_recorded_failure_elapsed_ms_with_legacy_zero_default(self):
        _, root = self.make_root()
        store = CardStore(root, "alice")
        reserve_session(root, "alice", "web", "s1")
        for identity, metadata in (("old_failure", {}), ("new_failure", {"elapsed_ms": 125})):
            integration = IntegrationStore(store, "web", "s1", identity)
            integration.start()
            store.append("web", "s1", identity, "user_text", {"text": identity}, level="initial")
            integration.finish("failed", metadata=metadata)

        app = create_app(service=WebRunService(root))
        response = self.request(app, "GET", "/api/users/alice/sessions/s1/history")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item["integration_id"]: (item["status"], item["elapsed_ms"])
             for item in response.json()["integrations"]},
            {"old_failure": ("failed", 0), "new_failure": ("failed", 125)},
        )

    def test_history_paginates_raw_sequences_from_newest_to_oldest(self):
        _, root = self.make_root()
        texts = [text for n in range(1, 46) for text in (f"question {n}", f"answer {n}")]
        card_seed(root, texts=texts)
        service, seen, before = WebRunService(root), [], None
        while True:
            page = service.history("alice", "s1", limit=20, before=before)
            self.assertLessEqual(len(page["cards"]), 20)
            seen = page["messages"] + seen
            pagination = page["pagination"]
            self.assertEqual(pagination["cursor_unit"], "raw_seq")
            self.assertEqual(pagination["total_cards"], 90)
            if not pagination["has_more_before"]:
                break
            before = pagination["next_before"]
        self.assertEqual([m["content"] for m in seen], texts)
        self.assertEqual(len({m["card_id"] for m in seen}), 90)

    def test_layered_history_keeps_turns_and_loads_only_selected_receipts(self):
        _, root = self.make_root()
        store = CardStore(root, "alice")
        service = WebRunService(root)
        receipt = None
        for iid in ("one", "two"):
            run = IntegrationStore(store, "web", "s1", iid)
            run.start()
            store.append("web", "s1", iid, "user_text", {"text": iid},
                         level="initial", event_key=f"{iid}:initial")
            if iid == "one":
                store.append("web", "s1", iid, "agent_text", {"text": "progress"}, level="interim")
                call, _ = run.register_tool("same-id", {"name": "file", "arguments": {"path": "x" * 500}})
                for index in range(125):
                    store.append("web", "s1", iid, "agent_text", {"text": f"step {index}"}, level="interim")
                receipt = run.tool_result(call["execution_id"], {"ok": True, "result": "only-on-demand"},
                                          status="completed", duration_ms=40)
            run.request_started()
            run.request_finished(accepted_seq=store.snapshot("web", "s1").last_seq)
            run.finish("completed", final_payload={"text": f"reply {iid}", "reasoning": "private-step"})

        assert receipt is not None

        def read(**options):
            return service.history("alice", "s1", **options)

        latest = read(view="turns", limit=1)
        self.assertEqual(latest["pagination"]["cursor_unit"], "integration")
        second = read(view="process", integration_id="two")
        self.assertEqual(second["integrations"][0]["integration_number"], 2)
        first = read(view="turns", before=latest["pagination"]["next_before"], limit=1)
        self.assertEqual([c["raw_level"] for c in first["cards"]], ["initial", "final"])
        self.assertEqual([m["content"] for m in first["messages"]], ["one", "reply one"])
        self.assertTrue(first["integrations"][0]["has_process"])
        for hidden in ("private-step", "progress", "only-on-demand"):
            self.assertNotIn(hidden, json.dumps(first))
        cursor, seqs = 0, []
        while True:
            page = read(view="process", integration_id="one", after=cursor, limit=20)
            self.assertLessEqual(len(page["cards"]), 20)
            self.assertNotIn("only-on-demand", json.dumps(page))
            self.assertNotIn("reply one", json.dumps(page))
            if not cursor:
                tool = page["cards"][1]["tool"]
                self.assertEqual(tool["detail_seq"], receipt.seq)
                self.assertEqual(tool["status"], "success")
                self.assertNotIn("original_call", tool)
                self.assertTrue(tool["arguments_truncated"])
            seqs.extend(c["seq"] for c in page["cards"])
            cursor = page["pagination"]["last_seq"]
            if not page["pagination"]["has_more_after"]:
                break
        self.assertEqual(len(seqs), 128)
        self.assertEqual(seqs, sorted(set(seqs)))
        previous = read(view="process", integration_id="one", before=seqs[60], limit=20)
        self.assertEqual([c["seq"] for c in previous["cards"]], seqs[40:60])
        self.assertIn("private-step", json.dumps(page))
        detail = read(view="tool", integration_id="one", tool_seq=receipt.seq)
        self.assertIn("only-on-demand", detail["cards"][0]["tool"]["result_text"])
        self.assertNotIn("user_messages", detail)
        with self.assertRaises(NotFoundError):
            read(view="tool", integration_id="two", tool_seq=receipt.seq)
        with self.assertRaises(NotFoundError):
            read(view="process", integration_id="missing")
        self.assertEqual(read(limit=1)["pagination"]["cursor_unit"], "raw_seq")

    def test_recovery_pins_pending_tools_without_advancing_the_raw_checkpoint(self):
        _, root = self.make_root()
        store = CardStore(root, "alice")
        run = IntegrationStore(store, "web", "s1", "active")
        run.start()
        store.append("web", "s1", run.id, "user_text", {"text": "q"}, level="initial")
        pending, _ = run.register_tool("slow", {"name": "shell", "arguments": {"command": "slow"}})
        last = None
        for index in range(54):
            call, _ = run.register_tool(f"fast-{index}", {"name": "file", "arguments": {"path": "x"}})
            last = run.tool_result(call["execution_id"], {"ok": True, "result": "on-demand"},
                                   status="completed", duration_ms=15)
        service = WebRunService(root)
        app = create_app(service=service)
        assert last is not None
        path = f"/api/users/alice/sessions/s1/history?view=recovery&before={last.seq + 1}&limit=100"
        for settled in (False, True):
            if settled:
                run.tool_result(pending["execution_id"], {"ok": True, "result": "after-watermark"},
                                status="completed", duration_ms=200)
            response = self.request(app, "GET", path)
            self.assertEqual(response.status_code, 200)
            page = response.json()
            self.assertEqual(len(page["cards"]), 100)
            self.assertEqual(page["pagination"]["next_before"], last.seq - 99)
            self.assertEqual(page["pagination"]["last_seq"], last.seq)
            self.assertEqual(page["integrations"][0]["initial_card"]["message"]["content"], "q")
            anchor, = page["pending_tools"]
            self.assertEqual(anchor["tool"]["execution_id"], pending["execution_id"])
            self.assertEqual(anchor["tool"]["status"], "running")
            self.assertNotIn("after-watermark", json.dumps(page))
            self.assertNotIn("on-demand", json.dumps(page))
            tool = page["cards"][-1]["tool"]
            detail = service.history("alice", "s1", view="tool", integration_id=run.id, tool_seq=tool["detail_seq"])
            self.assertIn("on-demand", detail["cards"][0]["tool"]["result_text"])
        raw = service.history("alice", "s1", limit=1)
        self.assertNotIn("pending_tools", raw)
        self.assertIn("after-watermark", raw["cards"][0]["tool"]["result_text"])

    def test_layered_history_keeps_interim_distinct_and_bounds_unfinished_turns(self):
        _, root = self.make_root()
        store = CardStore(root, "alice")
        service = WebRunService(root)
        run = IntegrationStore(store, "web", "s1", "unfinished")
        run.start()
        store.append("web", "s1", run.id, "user_text", {"text": "q"}, level="initial")
        for index in range(41):
            store.append("web", "s1", run.id, "agent_text", {"text": f"step {index}"}, level="interim")

        for closed in (False, True):
            if closed:
                run.finish("failed")
            head = service.history("alice", "s1", view="turns")
            self.assertEqual([c["raw_level"] for c in head["cards"]], ["initial", "interim"])
            self.assertEqual([m["content"] for m in head["messages"]], ["q", "step 40"])
            turn = head["integrations"][0]
            self.assertEqual(turn["response_closed"], closed)
            self.assertTrue(turn["has_process"])
            self.assertNotIn("final_seq", turn)
            steps = service.history("alice", "s1", view="process", integration_id=run.id, limit=40)
            self.assertEqual([m["content"] for m in steps["messages"]], [f"step {i}" for i in range(40)])
            self.assertFalse(steps["pagination"]["has_more_after"])

        short = IntegrationStore(store, "web", "s1", "short")
        short.start()
        store.append("web", "s1", short.id, "user_text", {"text": "q2"}, level="initial")
        short.request_started()
        short.request_finished(accepted_seq=store.snapshot("web", "s1").last_seq)
        short.finish("completed", final_payload={"text": "no steps"})
        self.assertFalse(service.history("alice", "s1", view="turns", limit=1)["integrations"][0]["has_process"])

    def test_plan_history_rolls_up_closed_runs_without_paging_back_to_creation(self):
        _, root = self.make_root()
        store = CardStore(root, "alice")
        service = WebRunService(root)
        plan_id = "plan_12345678"

        def start(iid, text, metadata=None):
            run = IntegrationStore(store, "web", "s1", iid)
            run.start()
            store.append("web", "s1", iid, "user_text", {"text": text, "metadata": metadata or {}},
                         level="initial", event_key=f"{iid}:initial")
            return run

        def finish(run, tokens, *, status="completed", **metadata):
            run.request_started()
            run.request_finished(accepted_seq=store.snapshot("web", "s1").last_seq)
            run.finish(status, final_payload={"text": run.id}, metadata={
                "usage": {"prompt_tokens": tokens, "completion_tokens": 1,
                          "cached_prompt_tokens": tokens // 2, "provider_request_count": 1},
                "elapsed_ms": 20, **metadata,
            })

        finish(start("create", "先制定计划"), 20, status="limited",
               stop_reason="task_plan_approval_required", task_plan_id=plan_id)
        waiting = service.history("alice", "s1")["integrations"][-1]
        self.assertEqual(waiting["task_plan_stage"], "creation")
        self.assertNotIn("task_plan_total", waiting)
        finish(start("ordinary", "独立提问"), 900)
        finish(start("step1", f"【任务计划自动执行】\n计划 ID：{plan_id}\n当前步骤：step_1"), 40)
        last = start("execute", "续跑提示", {"task_plan_id": plan_id})
        history = service.history("alice", "s1")
        self.assertFalse(any("task_plan_total" in item for item in history["integrations"]))
        self.assertEqual([item["content"] for item in history["user_messages"]], ["先制定计划", "独立提问"])

        finish(last, 60)
        page = service.history("alice", "s1", limit=1)
        self.assertEqual([card["integration_id"] for card in page["cards"]], ["execute"])
        total = page["integrations"][0]["task_plan_total"]
        self.assertEqual(total["elapsed_ms"], 60)
        self.assertEqual(total["usage"]["prompt_tokens"], 120)
        self.assertEqual(total["usage"]["completion_tokens"], 3)
        self.assertEqual(total["usage"]["cached_prompt_tokens"], 60)
        self.assertEqual(total["usage"]["cache_hit_rate"], .5)
        self.assertEqual(total["usage"]["provider_request_count"], 3)

    def test_active_create_and_close_session_api_uses_durable_reservations(
        self,
    ) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))

        first = self.request(app, "GET", "/api/users/alice/sessions/active")
        self.assertEqual(first.status_code, 200)
        first_payload = first.json()
        first_id = first_payload["session"]["session_id"]
        self.assertTrue(first_payload["created"])
        self.assertTrue(first_id.startswith("conv_"))
        history_dir = root / "users" / "alice" / "history"
        self.assertFalse((history_dir / first_id).exists())
        renamed = self.request(
            app,
            "PATCH",
            f"/api/users/alice/sessions/{first_id}",
            json={"title": "零轮会话"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["session"]["title"], "零轮会话")

        restored = self.request(app, "GET", "/api/users/alice/sessions/active")
        self.assertFalse(restored.json()["created"])
        self.assertEqual(restored.json()["session"]["session_id"], first_id)

        created = self.request(app, "POST", "/api/users/alice/sessions")
        second_id = created.json()["session"]["session_id"]
        self.assertNotEqual(second_id, first_id)
        closed = self.request(
            app,
            "POST",
            f"/api/users/alice/sessions/{second_id}/close",
        )
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["session"]["state"], "closed")
        self.assertEqual(closed.json()["memory"]["reason"], "already_processed")

        replacement = self.request(app, "GET", "/api/users/alice/sessions/active")
        replacement_id = replacement.json()["session"]["session_id"]
        self.assertTrue(replacement.json()["created"])
        self.assertNotIn(replacement_id, {first_id, second_id})
        deleted = self.request(
            app,
            "DELETE",
            f"/api/users/alice/sessions/{replacement_id}",
        )
        self.assertEqual(deleted.status_code, 200)

    def test_client_scoped_sessions_and_leases_isolate_browser_pages(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        app = create_app(service=service)
        client_a = "web_client_a"
        client_b = "web_client_b"

        active_a = self.request(
            app, "GET", f"/api/users/alice/sessions/active?client_id={client_a}"
        ).json()
        active_b = self.request(
            app, "GET", f"/api/users/alice/sessions/active?client_id={client_b}"
        ).json()
        self.assertEqual(active_a["active_key"], f"interactive:alice:{client_a}")
        self.assertEqual(active_b["active_key"], f"interactive:alice:{client_b}")
        self.assertNotEqual(active_a["active_key"], active_b["active_key"])

        service._active_runs["run_client_a"] = ActiveRun(
            "run_client_a", "alice", active_a["session"]["session_id"]
        )
        created = self.request(
            app,
            "POST",
            "/api/users/alice/sessions",
            json={"client_id": client_b},
        )
        self.assertEqual(created.status_code, 200, created.text)
        service._active_runs.pop("run_client_a", None)

        session_id = created.json()["session"]["session_id"]
        leased = self.request(
            app,
            "POST",
            f"/api/users/alice/sessions/{session_id}/lease",
            json={"client_id": client_a},
        )
        self.assertEqual(leased.status_code, 200, leased.text)
        self.assertEqual(leased.json()["active_clients"], 2)

        deferred = self.request(
            app,
            "POST",
            f"/api/users/alice/sessions/{session_id}/close?client_id={client_a}",
        )
        self.assertEqual(deferred.status_code, 200, deferred.text)
        self.assertFalse(deferred.json()["closed"])
        self.assertTrue(deferred.json()["deferred"])
        self.assertEqual(deferred.json()["active_clients"], 1)

        closed = self.request(
            app,
            "POST",
            f"/api/users/alice/sessions/{session_id}/close?client_id={client_b}",
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertTrue(closed.json()["closed"])
        self.assertFalse(closed.json()["deferred"])

    def test_close_without_client_cannot_bypass_a_durable_live_link(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        active = self.request(
            app, "GET", "/api/users/alice/sessions/active?client_id=web_live_client"
        ).json()
        session_id = active["session"]["session_id"]
        result = self.request(
            app, "POST", f"/api/users/alice/sessions/{session_id}/close"
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse(result.json()["closed"])
        self.assertTrue(result.json()["deferred"])
        self.assertEqual(result.json()["active_clients"], 1)

    def test_active_session_supports_app_source_without_sharing_web_binding(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        client_id = "app_android-device"

        app_active = self.request(
            app,
            "GET",
            f"/api/users/alice/sessions/active?source=app&client_id={client_id}",
        )
        self.assertEqual(app_active.status_code, 200, app_active.text)
        app_payload = app_active.json()
        self.assertEqual(app_payload["active_key"], f"app:alice:{client_id}")
        self.assertEqual(app_payload["session"]["source"], "app")
        self.assertTrue(app_payload["session"]["session_id"].startswith("app-"))
        self.assertEqual(app_payload["active_clients"], 1)

        restored = self.request(
            app,
            "GET",
            f"/api/users/alice/sessions/active?source=app&client_id={client_id}",
        ).json()
        self.assertFalse(restored["created"])
        self.assertEqual(
            restored["session"]["session_id"],
            app_payload["session"]["session_id"],
        )

        web_active = self.request(
            app,
            "GET",
            f"/api/users/alice/sessions/active?client_id={client_id}",
        ).json()
        self.assertEqual(web_active["active_key"], f"interactive:alice:{client_id}")
        self.assertEqual(web_active["session"]["source"], "web")
        self.assertNotEqual(
            web_active["session"]["session_id"],
            app_payload["session"]["session_id"],
        )

    def test_session_delete_rejects_other_page_lease_and_allows_expired_lease(
        self,
    ) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        app = create_app(service=service)
        client_a = "web_client_a"
        client_b = "web_client_b"
        created = self.request(
            app,
            "POST",
            "/api/users/alice/sessions",
            json={"client_id": client_a},
        ).json()
        session_id = created["session"]["session_id"]
        self.request(
            app,
            "POST",
            f"/api/users/alice/sessions/{session_id}/lease",
            json={"client_id": client_b},
        )

        blocked = self.request(
            app,
            "DELETE",
            f"/api/users/alice/sessions/{session_id}?client_id={client_a}",
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)

        with service._active_runs_lock:
            service._session_leases[("alice", "web", session_id)][client_b] = 0.0
        from run.history.store import connection
        with connection(root, "alice", write=True) as database:
            database.execute(
                "UPDATE card_leases SET expires_at=0 WHERE session_key=? AND client_id=?",
                (__import__("run.cards", fromlist=["session_key"]).session_key("web", session_id), client_b),
            )
        deleted = self.request(
            app,
            "DELETE",
            f"/api/users/alice/sessions/{session_id}?client_id={client_a}",
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_stream_chat_uses_client_scoped_history_key_and_touches_lease(self) -> None:
        _, root = self.make_root()
        requests: list[dict[str, Any]] = []

        def source(request, **_kwargs):
            requests.append(request)
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        from run.history import reserve_session
        reserve_session(root, "alice", "web", "client-session")
        events = list(
            service.stream_chat(
                "alice",
                "client-session",
                "hello",
                cancel_event=threading.Event(),
                client_id="web_client_a",
            )
        )
        self.assertEqual([event.type for event in events], ["done"])
        self.assertEqual(
            requests[0]["_history_active_key"],
            "interactive:alice:web_client_a",
        )
        self.assertIn(
            "web_client_a",
            service._session_leases[("alice", "web", "client-session")],
        )

    def test_stream_chat_keeps_app_source_and_device_scoped_history_key(self) -> None:
        _, root = self.make_root()
        requests: list[dict[str, Any]] = []

        def source(request, **_kwargs):
            requests.append(request)
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        from run.history import reserve_session
        reserve_session(root, "alice", "app", "app-session")
        events = list(
            service.stream_chat(
                "alice",
                "app-session",
                "hello",
                cancel_event=threading.Event(),
                source="app",
                client_id="app_android-device-a",
            )
        )
        self.assertEqual([event.type for event in events], ["done"])
        self.assertEqual(requests[0]["source"], "app")
        self.assertEqual(
            requests[0]["_history_active_key"],
            "app:alice:app_android-device-a",
        )
        self.assertIn(
            "app_android-device-a",
            service._session_leases[("alice", "app", "app-session")],
        )

    def test_delete_all_sessions_includes_uncommitted_reservations(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        self.request(app, "GET", "/api/users/alice/sessions/active")
        self.request(app, "POST", "/api/users/alice/sessions")

        deleted = self.request(app, "DELETE", "/api/users/alice/sessions")

        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["deleted_sessions"], 2)
        sessions = self.request(app, "GET", "/api/users/alice/sessions")
        self.assertEqual(sessions.json()["sessions"], [])

    def test_session_rename_is_persisted_without_changing_sort_time(self):
        _, root = self.make_root()
        history = card_seed(root)
        before = find_record(root, "alice", "web", "s1")
        assert before is not None
        app = create_app(service=WebRunService(root))
        response = self.request(app, "PATCH", "/api/users/alice/sessions/s1", json={"title": "  我的重要对话  "})
        self.assertEqual(response.status_code, 200, response.text)
        after = find_record(root, "alice", "web", "s1")
        assert after is not None
        self.assertEqual(after["title"], "我的重要对话")
        self.assertEqual(after["updated_at"], before["updated_at"])
        raw = history.cards
        history.store.append("web", "s1", "new", "user_text", {"text": "new input"}, level="initial")
        found_record = find_record(root, "alice", "web", "s1")
        assert found_record is not None
        self.assertEqual(found_record["title"], "我的重要对话")
        self.assertEqual(history.cards[:-1], raw)

    def test_session_list_uses_cursor_pagination_and_raw_body_search(self):
        _, root = self.make_root()
        for n in range(12):
            card_seed(root, f"page-{n:02d}", (f"普通消息 {n}", "检索暗号" if n == 7 else "普通回答"))
        service = WebRunService(root)
        first = service.sessions("alice", limit=5)
        second = service.sessions("alice", limit=5, before=first["next_cursor"])
        self.assertEqual(len(first["sessions"]), 5)
        self.assertEqual(len(second["sessions"]), 5)
        self.assertTrue({s["session_id"] for s in first["sessions"]}.isdisjoint({s["session_id"] for s in second["sessions"]}))
        self.assertEqual([s["session_id"] for s in service.sessions("alice", query="检索暗号")["sessions"]], ["page-07"])

    def test_session_list_filters_by_shanghai_metadata_date(self):
        _, root = self.make_root()
        for sid, stamp in {"previous-day": "2026-09-25T15:59:00+00:00", "selected-older": "2026-09-25T16:30:00+00:00", "selected-newer": "2026-09-25T17:30:00+00:00"}.items():
            card_seed(root, sid)
            mutate_registry_record(root, "alice", "web", sid, lambda r: r, updated_at=stamp)
        service = WebRunService(root)
        first = service.sessions("alice", source="all", archive_date="2026-09-26", limit=1)
        self.assertEqual(first["sessions"][0]["session_id"], "selected-newer")
        second = service.sessions("alice", source="all", archive_date="2026-09-26", limit=1, before=first["next_cursor"])
        self.assertEqual(second["sessions"][0]["session_id"], "selected-older")
        self.assertFalse(second["has_more"])
        invalid = self.request(create_app(service=service), "GET", "/api/users/alice/sessions?date=2026-02-30")
        self.assertEqual(invalid.status_code, 400)

    def test_session_rename_validates_title(self):
        _, root = self.make_root()
        card_seed(root)
        app = create_app(service=WebRunService(root))
        for title in ("", "   ", "bad\nname", "x" * 81):
            with self.subTest(title=title):
                self.assertEqual(self.request(app, "PATCH", "/api/users/alice/sessions/s1", json={"title": title}).status_code, 400)

    def test_session_delete_erases_raw_keeps_tombstone_and_preserves_other_users(self):
        _, root = self.make_root()
        history = card_seed(root)
        bob = card_seed(root, user="bob")
        self.assertEqual(len(history.cards), 2)
        bob_before = bob.cards
        app = create_app(service=WebRunService(root))
        response = self.request(app, "DELETE", "/api/users/alice/sessions/s1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["deleted"])
        self.assertEqual(history.cards, [])
        tombstone = history.store.session("web", "s1")
        assert tombstone is not None
        self.assertEqual(tombstone["lifecycle"], "deleted")
        self.assertEqual(tombstone["record_json"], "{}")
        self.assertEqual(tombstone["last_seq"], 0)
        self.assertEqual(bob.cards, bob_before)
        self.assertEqual(self.request(app, "GET", "/api/users/alice/sessions/s1/history").status_code, 404)
        self.assertEqual(self.request(app, "DELETE", "/api/users/alice/sessions/s1").status_code, 404)

    def test_session_manual_compression_commits_verified_view_and_preserves_raw(self):
        _, root = self.make_root()
        history = card_seed(root, texts=("用户原文" * 2000, "回复原文" * 2000))
        before = history.cards
        service = WebRunService(root, context_compressor=card_compressor)
        result = service.compress_session("alice", "s1")
        self.assertTrue(result["compressed"] and result["compression_verified"])
        self.assertEqual(result["absorbed_cards"], 1)
        self.assertEqual([c.raw_payload_json for c in history.store.raw_page("web", "s1")],
                         [c.raw_payload_json for c in before])
        self.assertEqual(result["memory"]["target_seq"], 2)
        found_record = find_record(root, "alice", "web", "s1")
        assert found_record is not None
        self.assertEqual(found_record["memory_processed_seq"], 0)

    def test_session_manual_compression_queues_memory_without_synchronous_extraction(self):
        _, root = self.make_root()
        card_seed(root, texts=("用户事实" * 2000, "回答" * 2000))
        wakes = []
        service = WebRunService(root, context_compressor=card_compressor, memory_waker=lambda: wakes.append(True))
        with patch("web.services.run_control.extract_card_memory") as extract:
            result = service.compress_session("alice", "s1")
        self.assertEqual(result["memory"]["status"], "queued")
        self.assertEqual(wakes, [True])
        extract.assert_not_called()

    def test_summary_card_reads_only_the_requested_scope_and_supports_legacy_json(self):
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        route = "/api/users/alice/sessions/s1/summary-card"
        store = CardStore(root, "alice")
        response = self.request(app, "GET", route)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertIsNone(response.json()["summary"])
        self.assertFalse(store.path.exists())

        for source in ("web", "app"):
            card_seed(root, texts=(f"{source} original", "previous answer " * 800), source=source)
        latest = compact(store, "web", "s1", summarize=lambda _: {"checkpoint": "## 当前目标\n接着完成验证。"})
        legacy = compact(store, "app", "s1", summarize=lambda _: {"task": "app-private"})
        old_payload = {"current_work": "app-private", "meta": {"compaction_stage": 1}}
        with store.db(write=True) as db:
            db.execute("UPDATE context_cards SET view_payload=? WHERE card_id=?",
                       (json.dumps(old_payload), legacy.summary_card_id))
        original = store.path.read_bytes()
        web = self.request(app, "GET", route).json()
        self.assertTrue(web["has_summary"])
        self.assertEqual(web["summary"]["card_id"], latest.summary_card_id)
        self.assertEqual(web["summary"]["retained_user_seqs"], [1])
        self.assertEqual(web["summary"]["format"], "markdown")
        self.assertEqual(web["summary"]["checkpoint_text"], "## 当前目标\n接着完成验证。")
        self.assertEqual(web["summary"]["covered_through_seq"], 2)
        self.assertIsNotNone(web["summary"]["created_at"])
        self.assertEqual(web["context_stats"]["active_tokens"], latest.after_tokens)
        app_summary = self.request(app, "GET", route + "?source=app").json()["summary"]
        self.assertEqual(app_summary["format"], "json")
        self.assertEqual(json.loads(app_summary["checkpoint_text"]), old_payload)
        self.assertIsNone(app_summary["created_at"])
        self.assertIsNone(self.request(app, "GET", route.replace("/alice/", "/bob/")).json()["summary"])
        self.assertEqual(self.request(app, "GET", route + "?source=subagent").status_code, 400)
        self.assertEqual(store.path.read_bytes(), original)
        self.assertFalse(CardStore(root, "bob").path.exists())

    def test_session_manual_compression_excludes_recovered_orphans_but_blocks_live_work(self):
        _, root = self.make_root()
        history = card_seed(root, texts=("用户原文" * 2000, "回复原文" * 2000))
        lost = IntegrationStore(history.store, "web", "s1", "lost")
        lost.start()
        execution, _ = lost.register_tool("call-old", {"name": "shell", "arguments": {}})
        service = WebRunService(root, context_compressor=card_compressor)
        app = create_app(service=service)
        endpoint = "/api/users/alice/sessions/s1/compress"

        self.assertEqual(self.request(app, "POST", endpoint).status_code, 409)
        lost.finish("cancelled")
        self.assertEqual(self.request(app, "POST", endpoint).status_code, 409)
        with history.store.db(write=True) as db:
            db.execute("UPDATE card_integrations SET owner_pid=987654321,owner_token='other' "
                       "WHERE integration_id='lost'")
        following = IntegrationStore(history.store, "web", "s1", "following")
        with patch("run.infra.process_identity_matches", return_value=False):
            self.assertEqual(following.recover_interrupted(), ["lost"])
        record = find_record(root, "alice", "web", "s1")
        assert record is not None
        self.assertEqual(record["run_state"], "idle")

        following.start()
        self.assertEqual(self.request(app, "POST", endpoint).status_code, 409)
        following.finish("cancelled")
        before = [card.raw_payload_json for card in history.cards]
        response = self.request(app, "POST", endpoint)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["compressed"])
        self.assertTrue(response.json()["compression_verified"])
        self.assertEqual([card.raw_payload_json for card in history.cards], before)
        with history.store.db() as db:
            tool = db.execute("SELECT * FROM card_tool_executions WHERE execution_id=?",
                              (execution["execution_id"],)).fetchone()
        self.assertEqual(tool["status"], "interrupted_unknown")
        self.assertTrue(tool["execution_live"])
        self.assertIsNone(tool["finished_at"])

    def test_session_manual_compression_reports_queue_failure_after_view_commit(self):
        _, root = self.make_root()
        history = card_seed(root, texts=("用户事实" * 2000, "回答" * 2000))
        before = [c.raw_payload_json for c in history.cards]
        service = WebRunService(root, context_compressor=card_compressor)
        with patch("web.service.queue_memory_extraction", side_effect=RuntimeError("queue unavailable")):
            response = self.request(create_app(service=service), "POST", "/api/users/alice/sessions/s1/compress")
        self.assertEqual(response.status_code, 500)
        self.assertIn("压缩已提交", response.json()["error"]["message"])
        self.assertEqual([c.raw_payload_json for c in history.cards], before)
        self.assertEqual(history.store.snapshot("web", "s1").view_epoch, 1)

    def test_session_manual_compression_rejects_uncommitted_success_and_does_not_queue(self):
        _, root = self.make_root()
        history = card_seed(root)
        before = history.store.snapshot("web", "s1")
        service = WebRunService(root, context_compressor=lambda request, **kwargs: {"compressed": True})
        with patch("web.service.queue_memory_extraction") as queued:
            response = self.request(create_app(service=service), "POST", "/api/users/alice/sessions/s1/compress")
        self.assertEqual(response.status_code, 500)
        queued.assert_not_called()
        self.assertEqual(history.store.snapshot("web", "s1"), before)

    def test_session_memory_extraction_processes_uncovered_raw_seq_once(self):
        _, root = self.make_root()
        card_seed(root, texts=("first", "answer one", "remember latest", "answer two"))
        seen = []
        def analyze(**kwargs):
            seen.extend(kwargs["rounds"])
            return {"status": "completed", "candidate_count": 0, "candidates": [], "source": kwargs.get("source", {})}
        with patch("run.memory.analysis.analyze_memory_batch_resilient", side_effect=analyze):
            service = WebRunService(root)
            first = service.extract_session_memory("alice", "s1")
            repeated = service.extract_session_memory("alice", "s1")
        self.assertEqual(first["status"], "completed")
        self.assertEqual([r["seq"] for r in seen], [1, 2, 3, 4])
        self.assertEqual(repeated["status"], "skipped")
        found_record = find_record(root, "alice", "web", "s1")
        assert found_record is not None
        self.assertEqual(found_record["memory_processed_seq"], 4)

    def test_extract_memory_route_forwards_to_service(self) -> None:
        fake = FakeService()
        response = self.request(
            create_app(service=require_present(fake)),
            "POST",
            "/api/users/alice/sessions/s1/extract-memory",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["candidates"], 1)
        self.assertEqual(
            fake.seen,
            {"user": "alice", "session_id": "s1", "source": "web"},
        )

    def test_session_withdrawal_only_deactivates_view_and_retains_raw(self):
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                _, root = self.make_root()
                history = card_seed(root, texts=("first " * 1000, "answer " * 1000))
                app = create_app(service=WebRunService(root, context_compressor=card_compressor))
                if compressed:
                    response = self.request(app, "POST", "/api/users/alice/sessions/s1/compress")
                    self.assertEqual(response.status_code, 200, response.text)
                prefix = history.store.snapshot("web", "s1")
                card_seed(root, texts=("retry me", "partial answer"))
                before = [c.raw_payload_json for c in history.cards]

                response = self.request(app, "POST", "/api/users/alice/sessions/s1/withdraw-integration",
                                        json={"expected_integration_id": history.cards[-1].integration_id,
                                              "expected_integration_count": 2, "prompt": "retry me"})

                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["withdrawn"] and response.json()["raw_preserved"])
                self.assertEqual([c.raw_payload_json for c in history.cards], before)
                after = history.store.snapshot("web", "s1")
                self.assertEqual(after.cards, prefix.cards)
                self.assertEqual(after.history_tokens, prefix.history_tokens)

    def test_resend_checks_attachments_before_withdrawal_and_again_on_send(self):
        _, root = self.make_root()
        captured = []

        def source(request, **_kwargs):
            captured.append(request)
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        app = create_app(service=service)
        service.save_file("alice", "file_upload", "note.txt", b"first")
        service.save_file("bob", "file_upload", "private.txt", b"other")
        files = service.require_uploaded_files("alice", ["note.txt"])
        store = CardStore(root, "alice")
        reserve_session(root, "alice", "web", "s1")
        integration = IntegrationStore(store, "web", "s1", "attachment_resend")
        integration.start()
        store.append("web", "s1", integration.id, "user_text", {
            "text": "", "attachments": history_attachment_descriptors(files),
        }, level="initial")
        integration.request_started()
        integration.request_finished(accepted_seq=store.snapshot("web", "s1").last_seq)
        integration.finish("completed", final_payload={"text": "ok"})
        before = store.snapshot("web", "s1")
        url = "/api/users/alice/sessions/s1/withdraw-integration"
        checksums = {"note.txt": files[0]["checksum_sha256"]}
        media = {"uploaded_files": ["note.txt"], "upload_checksums": checksums}
        withdrawal = {"expected_integration_id": integration.id, "expected_integration_count": 1, "prompt": ""}
        for path, status in (("missing.txt", 404), ("../../bob/file_upload/private.txt", 400)):
            response = self.request(app, "POST", url, json={**withdrawal, "uploaded_files": [path]})
            self.assertEqual(response.status_code, status, response.text)
            self.assertEqual(store.snapshot("web", "s1"), before)

        for alias, status in (("other.txt", 400), ("./note.txt", 409)):
            selection = {"uploaded_files": ["note.txt", "./note.txt"], "upload_checksums": {alias: "0" * 64}}
            response = self.request(app, "POST", url, json={**withdrawal, **selection})
            self.assertEqual(response.status_code, status, response.text)
            self.assertEqual(store.snapshot("web", "s1"), before)

        file = root / "users/alice/file_upload/note.txt"
        file.write_bytes(b"other")  # Same size, different bytes.
        response = self.request(app, "POST", url, json={**withdrawal, **media})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(store.snapshot("web", "s1"), before)
        file.write_bytes(b"first")
        response = self.request(app, "POST", url, json={**withdrawal, **media})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["raw_preserved"])
        self.assertFalse(store.snapshot("web", "s1").cards)
        chat = {"user": "alice", "session_id": "s1", "prompt": "edited", **media}
        file.write_bytes(b"other")
        self.assertEqual(self.request(app, "POST", "/api/chat", json=chat).status_code, 409)
        self.assertFalse(captured)
        file.write_bytes(b"first")
        response = self.request(app, "POST", "/api/chat", json=chat)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(captured[0]["uploaded_files"], files)
        self.assertEqual(captured[0]["prompt"], "edited")

    def test_withdrawal_never_retargets_an_identical_earlier_input(self):
        for prompt in ("", "重复提问"):
            with self.subTest(prompt=prompt):
                _, root = self.make_root()
                app = create_app(service=WebRunService(root))
                url = "/api/users/alice/sessions/s1/withdraw-integration"
                messages = []
                for name in ("a.png", "b.png"):
                    attachments = [] if prompt else [{"name": name, "scope": "file_upload", "relative_path": name}]
                    messages.extend([{"role": "user", "content": prompt, "attachments": attachments},
                                     {"role": "assistant", "content": "ok"}])
                history = seed_history(root, "alice", "web", "s1", messages)
                first, _, last, _ = history.cards
                before = history.store.snapshot("web", "s1")
                body = {"expected_integration_count": 2, "prompt": prompt}
                self.assertEqual(self.request(app, "POST", url, json=body).status_code, 400)
                older = {**body, "expected_integration_id": first.integration_id}
                request = {**body, "expected_integration_id": last.integration_id}
                for stale in (older, {**request, "expected_integration_count": 1}):
                    self.assertEqual(self.request(app, "POST", url, json=stale).status_code, 409)
                    self.assertEqual(history.store.snapshot("web", "s1"), before)
                result = self.request(app, "POST", url, json=request)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["integration_id"], last.integration_id)
                self.assertEqual(result.json()["integration_count"], 2)
                after = history.store.snapshot("web", "s1")
                self.assertEqual([card.integration_id for card in after.cards], [first.integration_id] * 2)
                self.assertEqual(self.request(app, "POST", url, json=request).status_code, 409)
                self.assertEqual(history.store.snapshot("web", "s1"), after)
                self.assertEqual(len(history.cards), 4)
                self.assertEqual(self.request(app, "POST", url, json=older).status_code, 200)

    def test_session_withdrawal_rejects_stale_or_active_requests(self):
        _, root = self.make_root()
        history = card_seed(root)
        before = history.store.snapshot("web", "s1")
        service = WebRunService(root)
        app = create_app(service=service)
        body = {"expected_integration_id": history.cards[0].integration_id,
                "expected_integration_count": 1, "prompt": "different"}
        self.assertEqual(self.request(app, "POST", "/api/users/alice/sessions/s1/withdraw-integration", json=body).status_code, 409)
        service._active_runs["run_busy_undo"] = ActiveRun("run_busy_undo", "alice", "s1")
        body["prompt"] = "question"
        self.assertEqual(self.request(app, "POST", "/api/users/alice/sessions/s1/withdraw-integration", json=body).status_code, 409)
        self.assertEqual(history.store.snapshot("web", "s1"), before)

    def test_delete_all_sessions_is_scoped_and_erases_raw(self):
        _, root = self.make_root()
        histories = [card_seed(root, sid) for sid in ("s1", "s2")]
        card_seed(root, user="bob")
        app = create_app(service=WebRunService(root))
        response = self.request(app, "DELETE", "/api/users/alice/sessions")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted_sessions"], 2)
        self.assertEqual(self.request(app, "GET", "/api/users/alice/sessions").json()["sessions"], [])
        self.assertTrue(all(len(h.cards) == 0 for h in histories))
        self.assertIsNotNone(find_record(root, "bob", "web", "s1"))

    def test_active_session_cannot_be_deleted(self):
        _, root = self.make_root()
        history = card_seed(root, "busy")
        service = WebRunService(root)
        service._active_runs["run_busy_123"] = ActiveRun("run_busy_123", "alice", "busy")
        app = create_app(service=service)
        self.assertEqual(self.request(app, "DELETE", "/api/users/alice/sessions/busy").status_code, 409)
        self.assertEqual(self.request(app, "DELETE", "/api/users/alice/sessions").status_code, 409)
        self.assertEqual(len(history.cards), 2)

    def test_history_summary_manual_retry_api_requeues_and_wakes_worker(self) -> None:
        _, root = self.make_root()
        card_seed(root, "summary-retry", ("请总结", "稍后生成摘要"))
        close_session(root, "alice", "web", "summary-retry")
        queue_summary(root, "alice", "web", "summary-retry")
        claim = claim_pending_summary(root, "alice")
        finish_summary_claim(
            root,
            "alice",
            "web",
            "summary-retry",
            claim_id=claim["summary_claim_id"],
            error={"message": "首次生成失败"},
        )
        wakes: list[bool] = []
        service = WebRunService(root, summary_waker=lambda: wakes.append(True))
        app = create_app(service=service)

        response = self.request(
            app,
            "POST",
            "/api/users/alice/sessions/summary-retry/summary/retry",
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["queued"])
        self.assertEqual(response.json()["session"]["summary_status"], "queued")
        self.assertEqual(wakes, [True])
        missing = self.request(
            app,
            "POST",
            "/api/users/alice/sessions/missing/summary/retry",
        )
        self.assertEqual(missing.status_code, 404)

        card_seed(root, "open-summary", ("尚未关闭",))
        conflict = self.request(
            app,
            "POST",
            "/api/users/alice/sessions/open-summary/summary/retry",
        )
        self.assertEqual(conflict.status_code, 409)

    def test_not_found_invalid_source_and_cross_user_session(self) -> None:
        _, root = self.make_root()
        card_seed(root, "private", ("secret",))
        app = create_app(service=WebRunService(root))

        missing_user = self.request(app, "GET", "/api/users/mallory/sessions")
        self.assertEqual(missing_user.status_code, 404)
        self.assertEqual(missing_user.json()["error"]["code"], "not_found")
        invalid_source = self.request(
            app, "GET", "/api/users/alice/sessions?source=message%3A..%2Fescape"
        )
        self.assertEqual(invalid_source.status_code, 400)
        cross_user = self.request(app, "GET", "/api/users/bob/sessions/private/history")
        self.assertEqual(cross_user.status_code, 404)
        self.assertNotIn("secret", cross_user.text)

    def test_history_read_api_treats_web_cli_and_message_archives_equally(self) -> None:
        _, root = self.make_root()
        for source, session_id, content in (
            ("web", "web-session", "web content"),
            ("app", "app-session", "app content"),
            ("cli", "cli-session", "cli content"),
            ("message:telegram", "telegram-session", "telegram content"),
            ("background:cron:cron_1234abcd", "cron-session", "cron content"),
        ):
            card_seed(root, session_id, (content, f"reply {content}"), source=source, metadata={
                "memory_status": "queued" if source.startswith("message:") else "completed",
                "memory_target_seq": 2, "memory_queue_reason": "session_closed",
                "bound_platform": source.removeprefix("message:") if source.startswith("message:") else ""})
            if source != "web":
                close_session(root, "alice", source, session_id)

        app = create_app(service=WebRunService(root))
        all_sessions = self.request(
            app, "GET", "/api/users/alice/sessions?source=all"
        )
        self.assertEqual(all_sessions.status_code, 200, all_sessions.text)
        payload = all_sessions.json()
        self.assertEqual(payload["source"], "all")
        self.assertEqual(
            {item["source"] for item in payload["sessions"]},
            {"web", "app", "cli", "message:telegram", "background:cron:cron_1234abcd"},
        )
        app_session = next(
            item for item in payload["sessions"] if item["source"] == "app"
        )
        self.assertEqual(app_session["chain"], "interactive")
        telegram = next(
            item
            for item in payload["sessions"]
            if item["source"] == "message:telegram"
        )
        self.assertEqual(telegram["chain"], "message")
        self.assertEqual(telegram["bound_platform"], "telegram")
        self.assertEqual(telegram["memory_status"], "queued")
        self.assertEqual(telegram["memory_processed_seq"], 0)
        self.assertEqual(telegram["memory_target_seq"], 2)
        self.assertEqual(telegram["memory_queue_reason"], "session_closed")

        cli_history = self.request(
            app,
            "GET",
            "/api/users/alice/sessions/cli-session/history?source=cli",
        )
        self.assertEqual(cli_history.status_code, 200, cli_history.text)
        self.assertEqual(cli_history.json()["messages"][0]["content"], "cli content")
        app_history = self.request(
            app,
            "GET",
            "/api/users/alice/sessions/app-session/history?source=app",
        )
        self.assertEqual(app_history.status_code, 200, app_history.text)
        self.assertEqual(app_history.json()["messages"][0]["content"], "app content")
        telegram_history = self.request(
            app,
            "GET",
            "/api/users/alice/sessions/telegram-session/history?source=message%3Atelegram",
        )
        self.assertEqual(telegram_history.status_code, 200, telegram_history.text)
        self.assertEqual(
            telegram_history.json()["messages"][0]["content"],
            "telegram content",
        )
        cron_history = self.request(
            app,
            "GET",
            "/api/users/alice/sessions/cron-session/history?source=background%3Acron%3Acron_1234abcd",
        )
        self.assertEqual(cron_history.status_code, 200, cron_history.text)
        self.assertEqual(cron_history.json()["messages"][0]["content"], "cron content")

        read_only_boundary = self.request(
            app,
            "DELETE",
            "/api/users/alice/sessions/telegram-session?source=message%3Atelegram",
        )
        self.assertEqual(read_only_boundary.status_code, 400)
        app_delete = self.request(
            app,
            "DELETE",
            "/api/users/alice/sessions/app-session?source=app",
        )
        self.assertEqual(app_delete.status_code, 200, app_delete.text)

    def test_validation_and_internal_error_are_sanitized(self) -> None:
        invalid = self.request(
            create_app(service=require_present(FakeService())), "POST", "/api/chat", json={}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("input", invalid.text)
        secret = "API_KEY=super-secret"
        failed = self.request(
            create_app(service=require_present(FakeService(failure=RuntimeError(secret)))),
            "GET",
            "/api/health",
        )
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn(secret, failed.text)
        self.assertEqual(failed.json()["error"]["message"], "Web 服务处理请求失败")

    def test_web_run_generator_keeps_thread_affinity(self) -> None:
        _, root = self.make_root()
        lock = threading.RLock()
        thread_ids: list[int] = []

        def source(*_args, **_kwargs):
            with lock:
                thread_ids.append(threading.get_ident())
                try:
                    yield RunEvent(type="text_delta", content="ok")
                    yield RunEvent(type="done")
                finally:
                    thread_ids.append(threading.get_ident())

        service = WebRunService(root, event_source=source)
        events = list(
            service.stream_chat(
                "alice", "thread-affinity", "hello", cancel_event=threading.Event()
            )
        )
        self.assertEqual([event.type for event in events], ["text_delta", "done"])
        self.assertEqual(len(set(thread_ids)), 1)
        self.assertNotEqual(thread_ids[0], threading.get_ident())

    def test_closing_stream_consumer_releases_worker_when_output_queue_is_full(self) -> None:
        _, root = self.make_root()
        producer_reached_full_queue = threading.Event()
        session_id = "consumer-disconnect-full-queue"

        def source(*_args, **_kwargs):
            for index in range(1_000):
                if index == 33:
                    producer_reached_full_queue.set()
                yield RunEvent(type="text_delta", content=str(index))

        service = WebRunService(root, event_source=source)
        iterator = service.stream_chat(
            "alice",
            session_id,
            "start",
            cancel_event=threading.Event(),
        )
        self.assertEqual(next(iterator).type, "text_delta")
        self.assertTrue(producer_reached_full_queue.wait(timeout=2))

        iterator.close()

        worker_name = f"web-run-alice-{session_id}"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and any(
            thread.name == worker_name and thread.is_alive()
            for thread in threading.enumerate()
        ):
            time.sleep(0.01)
        self.assertFalse(any(
            thread.name == worker_name and thread.is_alive()
            for thread in threading.enumerate()
        ))
        with service._active_runs_lock:
            self.assertFalse(any(
                active.session_id == session_id
                for active in service._active_runs.values()
            ))

    def test_disconnected_consumer_keeps_slow_run_scoped_and_cancellable(self) -> None:
        _, root = self.make_root()
        session_id = "consumer-disconnect-slow"
        worker_started = threading.Event()
        release_worker = threading.Event()

        def source(*_args, **kwargs):
            worker_started.set()
            yield RunEvent(type="text_delta", content="partial")
            # Simulate a provider/tool that does not return immediately after
            # the client disconnects.  The ActiveRun must remain addressable
            # until this worker really exits.
            release_worker.wait(timeout=10)
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        iterator = service.stream_chat(
            "alice",
            session_id,
            "start",
            cancel_event=threading.Event(),
            run_id="run_slow_disconnect_123",
        )
        self.assertEqual(next(iterator).type, "text_delta")
        self.assertTrue(worker_started.wait(timeout=2))

        close_thread = threading.Thread(target=iterator.close)
        close_thread.start()
        try:
            deadline = time.monotonic() + 2
            active = None
            while time.monotonic() < deadline:
                with service._active_runs_lock:
                    active = service._active_runs.get("run_slow_disconnect_123")
                if active is not None:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(active)
            self.assertFalse(require_present(active).cancel_event.is_set())

            stopping = service.cancel_run(
                "alice",
                "run_slow_disconnect_123",
                source="web",
                session_id=session_id,
            )
            self.assertEqual(stopping["status"], "stopping")
            self.assertTrue(require_present(active).cancel_event.is_set())
        finally:
            release_worker.set()
            close_thread.join(timeout=3)
            self.assertFalse(close_thread.is_alive())

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service._active_runs_lock:
                if "run_slow_disconnect_123" not in service._active_runs:
                    break
            time.sleep(0.01)
        with service._active_runs_lock:
            self.assertNotIn("run_slow_disconnect_123", service._active_runs)

    def test_closing_stream_consumer_does_not_stop_source_iteration(self) -> None:
        _, root = self.make_root()
        session_id = "consumer-disconnect-drain"
        source_finished = threading.Event()

        def source(*_args, **_kwargs):
            try:
                yield RunEvent(type="text_delta", content="first")
                yield RunEvent(type="text_delta", content="after-disconnect")
                yield RunEvent(type="done")
            finally:
                source_finished.set()

        service = WebRunService(root, event_source=source)
        iterator = service.stream_chat(
            "alice",
            session_id,
            "start",
            cancel_event=threading.Event(),
            run_id="run_disconnect_drain",
        )
        self.assertEqual(next(iterator).type, "text_delta")
        iterator.close()

        self.assertTrue(source_finished.wait(timeout=2))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service._active_runs_lock:
                if "run_disconnect_drain" not in service._active_runs:
                    break
            time.sleep(0.01)
        with service._active_runs_lock:
            self.assertNotIn("run_disconnect_drain", service._active_runs)

    def test_web_guidance_queue_is_user_scoped_and_removed_after_run(self) -> None:
        _, root = self.make_root()
        seen: list[str] = []

        def source(request, **_kwargs):
            seen.append(request["_guidance_queue"].get(timeout=2))
            yield RunEvent(type="done", metadata={"run_id": request["run_id"]})

        service = WebRunService(root, event_source=source)
        iterator = service.stream_chat(
            "alice",
            "guided-session",
            "start",
            cancel_event=threading.Event(),
            run_id="run_guidance_123",
        )
        captured: list[RunEvent] = []
        worker = threading.Thread(target=lambda: captured.extend(iterator))
        worker.start()
        queued = service.submit_guidance(
            "alice",
            "run_guidance_123",
            "adjust target",
            source="web",
            session_id="guided-session",
        )
        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.submit_guidance(
                "bob",
                "run_guidance_123",
                "cross user",
                source="web",
                session_id="guided-session",
            )
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(queued["status"], "accepted_current_run")
        self.assertEqual(seen, ["adjust target"])
        self.assertEqual(captured[-1].metadata["run_id"], "run_guidance_123")
        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.submit_guidance(
                "alice",
                "run_guidance_123",
                "too late",
                source="web",
                session_id="guided-session",
            )

    def test_web_guidance_after_final_boundary_reports_undelivered(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        active = ActiveRun("run_guidance_closed", "alice", "guided-session")
        active.guidance.close()
        service._active_runs[active.run_id] = active

        response = service.submit_guidance(
            "alice",
            active.run_id,
            "continue as a new turn",
            source="web",
            session_id="guided-session",
        )

        self.assertIs(response["ok"], False)
        self.assertEqual(response["status"], "not_applied")
        self.assertEqual(response["error"]["code"], "guidance_closed")
        self.assertEqual(response["queued"], 0)
        self.assertEqual(active.guidance.qsize(), 0)

    def test_web_guidance_post_preserves_both_modes_in_the_mailbox(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        active = ActiveRun("run_guidance_modes", "alice", "guided-session")
        service._active_runs[active.run_id] = active
        app = create_app(service=service)
        for mode in ("background", "interrupt"):
            with self.subTest(mode=mode):
                response = self.request(app, "POST", "/api/runs/run_guidance_modes/guidance", json={
                    "user": "alice", "source": "web", "session_id": "guided-session",
                    "guidance_id": mode, "guidance": "adjust target", "mode": mode,
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "accepted_current_run")
                self.assertEqual(active.guidance.get_nowait(), GuidanceInput(
                    id=mode, text="adjust target", mode=mode,
                ))

    def test_web_run_controls_require_matching_session_and_source(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        active = ActiveRun(
            "run_scope_guard",
            "alice",
            "scope-a",
            source="web",
        )
        service._active_runs[active.run_id] = active

        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.submit_guidance(
                "alice",
                active.run_id,
                "wrong session",
                source="web",
                session_id="scope-b",
            )
        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.submit_guidance(
                "alice",
                active.run_id,
                "wrong source",
                source="app",
                session_id="scope-a",
            )
        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.cancel_run(
                "alice",
                active.run_id,
                source="web",
                session_id="scope-b",
            )
        self.assertFalse(active.cancel_event.is_set())

        accepted = service.submit_guidance(
            "alice",
            active.run_id,
            "matching scope",
            source="web",
            session_id="scope-a",
        )
        self.assertEqual(accepted["status"], "accepted_current_run")
        self.assertEqual(active.guidance.get_nowait(), "matching scope")
        cancelled = service.cancel_run(
            "alice",
            active.run_id,
            source="web",
            session_id="scope-a",
        )
        self.assertEqual(cancelled["status"], "stopping")
        self.assertTrue(active.cancel_event.is_set())

    def test_interleaved_runs_keep_guidance_cancel_and_event_metadata_in_scope(self) -> None:
        _, root = self.make_root()
        started = {session: threading.Event() for session in ("space-a", "space-b")}
        release = {session: threading.Event() for session in ("space-a", "space-b")}

        def source(request, **_kwargs):
            session_id = str(request["session_id"])
            started[session_id].set()
            # Deliberately provide forged event metadata; WebRunService must
            # replace it with the request's authoritative scope.
            yield RunEvent(
                type="text_delta",
                content=session_id,
                metadata={"source": "app", "session_id": "other-space"},
            )
            release[session_id].wait(timeout=2)
            yield RunEvent(
                type="done",
                metadata={"source": "app", "session_id": "other-space"},
            )

        service = WebRunService(root, event_source=source)
        streams = {
            session: service.stream_chat(
                "alice",
                session,
                "开始",
                cancel_event=threading.Event(),
                run_id=f"run_{session.replace('-', '_')}_123",
            )
            for session in ("space-a", "space-b")
        }
        captured: dict[str, list[RunEvent]] = {session: [] for session in streams}
        workers = [
            threading.Thread(
                target=lambda current=session: captured[current].extend(streams[current]),
                name=f"scope-test-{session}",
            )
            for session in streams
        ]
        for worker in workers:
            worker.start()
        self.assertTrue(started["space-a"].wait(timeout=2))
        self.assertTrue(started["space-b"].wait(timeout=2))

        with self.assertRaisesRegex(Exception, "运行不存在"):
            service.submit_guidance(
                "alice",
                "run_space_a_123",
                "不能进入 A",
                source="web",
                session_id="space-b",
            )
        accepted = service.submit_guidance(
            "alice",
            "run_space_a_123",
            "只给 A",
            source="web",
            session_id="space-a",
        )
        self.assertEqual(accepted["session_id"], "space-a")
        service.cancel_run(
            "alice",
            "run_space_a_123",
            source="web",
            session_id="space-a",
        )
        with service._active_runs_lock:
            active_b = service._active_runs.get("run_space_b_123")
            self.assertIsNotNone(active_b)
            self.assertFalse(require_present(active_b).cancel_event.is_set())

        release["space-a"].set()
        release["space-b"].set()
        for worker in workers:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

        for session, events in captured.items():
            self.assertEqual([event.type for event in events], ["text_delta", "done"])
            self.assertTrue(all(event.metadata["source"] == "web" for event in events))
            self.assertTrue(all(event.metadata["session_id"] == session for event in events))

    def test_web_run_control_http_requires_scope_fields(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        active = ActiveRun("run_scope_http", "alice", "scope-http", source="web")
        service._active_runs[active.run_id] = active
        app = create_app(service=service)

        missing_guidance_scope = self.request(
            app,
            "POST",
            "/api/runs/run_scope_http/guidance",
            json={"user": "alice", "guidance": "hello"},
        )
        self.assertEqual(missing_guidance_scope.status_code, 400, missing_guidance_scope.text)
        missing_cancel_scope = self.request(
            app,
            "POST",
            "/api/runs/run_scope_http/cancel",
            json={"user": "alice"},
        )
        self.assertEqual(missing_cancel_scope.status_code, 400, missing_cancel_scope.text)

    def test_web_guidance_accepts_attachment_only_and_revalidates_user_scope(
        self,
    ) -> None:
        _, root = self.make_root()
        upload = root / "users" / "alice" / "file_upload"
        upload.mkdir(parents=True)
        (upload / "clip.txt").write_text("media sidecar", "utf-8")
        service = WebRunService(root)
        active = ActiveRun("run_guidance_media", "alice", "guided-session")
        service._active_runs[active.run_id] = active

        response = service.submit_guidance(
            "alice",
            active.run_id,
            "",
            source="web",
            session_id="guided-session",
            guidance_id="guidance_media",
            uploaded_files=["clip.txt"],
        )

        queued = active.guidance.get_nowait()
        self.assertIsInstance(queued, GuidanceInput)
        self.assertEqual(queued.id, "guidance_media")
        self.assertEqual(queued.uploaded_files[0]["media_kind"], "file")
        self.assertEqual(response["status"], "accepted_current_run")
        self.assertEqual(response["uploaded_files"][0]["relative_path"], "clip.txt")
        with self.assertRaisesRegex(Exception, "上传文件不存在"):
            service.submit_guidance(
                "alice",
                active.run_id,
                "",
                source="web",
                session_id="guided-session",
                guidance_id="missing_media",
                uploaded_files=["missing.mp4"],
            )

    def test_web_cancel_run_is_user_scoped_and_sets_active_event(self) -> None:
        _, root = self.make_root()
        service = WebRunService(root)
        active = ActiveRun("run_cancel_123", "alice", "cancel-session")
        service._active_runs[active.run_id] = active

        response = self.request(
            create_app(service=service),
            "POST",
            "/api/runs/run_cancel_123/cancel",
            json={"user": "alice", "source": "web", "session_id": "cancel-session"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "stopping")
        self.assertTrue(active.cancel_event.is_set())

        active.cancel_event.clear()
        denied = self.request(
            create_app(service=service),
            "POST",
            "/api/runs/run_cancel_123/cancel",
            json={"user": "bob", "source": "web", "session_id": "cancel-session"},
        )
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertFalse(active.cancel_event.is_set())

        cascade = self.request(
            create_app(service=service),
            "POST",
            "/api/runs/run_cancel_123/cancel",
            json={
                "user": "alice", "source": "web", "session_id": "cancel-session",
                "cancel_subagents": False,
            },
        )
        self.assertEqual(cascade.status_code, 200, cascade.text)
        self.assertTrue(active.cancel_event.is_set())




    def test_explicit_cancel_keeps_terminal_done_visible_to_stream_consumer(
        self,
    ) -> None:
        _, root = self.make_root()

        def source(request, *, cancel_event, **_kwargs):
            yield RunEvent(type="text_delta", content="partial")
            self.assertTrue(cancel_event.wait(timeout=2))
            yield RunEvent(
                type="done",
                metadata={
                    "run_id": request["run_id"],
                    "committed": True,
                    "status": "cancelled",
                    "cancelled": True,
                },
            )

        service = WebRunService(root, event_source=source)
        iterator = service.stream_chat(
            "alice",
            "cancel-stream",
            "start",
            cancel_event=threading.Event(),
            run_id="run_cancel_stream_123",
        )
        self.assertEqual(next(iterator).type, "text_delta")
        service.cancel_run(
            "alice",
            "run_cancel_stream_123",
            source="web",
            session_id="cancel-stream",
        )
        terminal = list(iterator)
        self.assertEqual([event.type for event in terminal], ["done"])
        self.assertEqual(terminal[0].metadata["status"], "cancelled")

    def test_sse_order_and_payload_are_preserved(self) -> None:
        events = [
            RunEvent(type="reasoning_delta", content="think"),
            RunEvent(type="text_delta", content="hello"),
            RunEvent(
                type="tool_call_start",
                tool_call_id="c1",
                tool_name="clock",
                arguments={"x": 1},
            ),
            RunEvent(
                type="tool_call_result",
                tool_call_id="c1",
                tool_name="clock",
                result={"ok": True},
            ),
            RunEvent(type="usage", usage={"total_tokens": 3}),
            RunEvent(
                type="done", usage={"total_tokens": 3}, metadata={"committed": True}
            ),
        ]
        fake = FakeService(events=events)
        response = self.request(
            create_app(service=require_present(fake)),
            "POST",
            "/api/chat",
            json={"user": "alice", "session_id": "s1", "prompt": "hello"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.headers["content-type"].startswith("text/event-stream")
        )
        parsed = self.parse_sse(response.text)
        self.assertEqual([item[0] for item in parsed], [event.type for event in events])
        self.assertEqual(parsed[2][1]["arguments"], {"x": 1})
        self.assertEqual(parsed[3][1]["result"], {"ok": True})
        self.assertEqual(fake.seen["session_id"], "s1")
        self.assertFalse(require_present(fake.cancel_event).is_set())

    def test_chat_route_accepts_uploaded_files_without_text(self) -> None:
        fake = FakeService(events=[RunEvent(type="done")])
        response = self.request(
            create_app(service=require_present(fake)),
            "POST",
            "/api/chat",
            json={
                "user": "alice",
                "session_id": "attachment-only",
                "prompt": "",
                "uploaded_files": ["screenshot.png"],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(fake.seen["prompt"], "")
        self.assertEqual(fake.seen["uploaded_files"], ["screenshot.png"])

    def test_chat_route_forwards_app_source(self) -> None:
        fake = FakeService(events=[RunEvent(type="done")])
        response = self.request(
            create_app(service=require_present(fake)),
            "POST",
            "/api/chat",
            json={
                "user": "alice",
                "source": "app",
                "session_id": "app-session",
                "prompt": "hello from app",
                "client_id": "app_android-device-a",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(fake.seen["source"], "app")
        self.assertEqual(fake.seen["client_id"], "app_android-device-a")

    def test_plan_chat_route_starts_plan_stream_without_a_prompt(self) -> None:
        fake = FakeService(
            events=[
                RunEvent(type="text_delta", content="执行中"),
                RunEvent(type="done"),
            ]
        )
        response = self.request(
            create_app(service=require_present(fake)),
            "POST",
            "/api/chat",
            json={
                "user": "alice",
                "session_id": "s1",
                "prompt": "",
                "plan_id": "plan_12345678",
                "run_id": "run_plan_123",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [item[0] for item in self.parse_sse(response.text)], ["text_delta", "done"]
        )
        self.assertEqual(
            fake.seen,
            {
                "user": "alice",
                "session_id": "s1",
                "plan_id": "plan_12345678",
                "run_id": "run_plan_123",
            },
        )

    def test_stream_plan_uses_one_agent_run_for_multiple_steps(self) -> None:
        _, root = self.make_root()
        store = PlanStore(root, "alice")
        plan = store.create(
            normalize_plan(
                title="连续执行",
                description="单轮完成两步",
                user="alice",
                source="web",
                session_id="s1",
                steps=[
                    {
                        "step_id": "step_1",
                        "title": "第一步",
                        "description": "执行第一步",
                        "critical": True,
                    },
                    {
                        "step_id": "step_2",
                        "title": "第二步",
                        "description": "执行第二步",
                        "depends_on": ["step_1"],
                        "critical": True,
                    },
                ],
            )
        )
        requests: list[dict[str, Any]] = []

        def source(request, **_kwargs):
            requests.append(request)
            context = {
                "root": str(root),
                "user": "alice",
                "source": "web",
                "session_id": "s1",
                "task_plan_id": plan["plan_id"],
                "task_plan_mode": request["_task_plan_mode"],
                "run_id": request["run_id"],
                "integration_id": request["_plan_integration_id"],
            }
            from plugins.task_plan.tool import run as run_task_plan_tool

            for index in (1, 2):
                result = run_task_plan_tool(
                    action="step_done",
                    plan_id=plan["plan_id"],
                    step_id=f"step_{index}",
                    result=f"步骤 {index} 完成",
                    context=context,
                )
                yield RunEvent(
                    type="tool_call_result",
                    tool_call_id=f"call_{index}",
                    tool_name="task_plan",
                    result=result,
                )
            yield RunEvent(type="text_delta", content="全部完成")
            yield RunEvent(type="done")

        service = WebRunService(root, event_source=source)
        events = list(
            service.stream_plan(
                "alice",
                "s1",
                plan["plan_id"],
                cancel_event=threading.Event(),
                run_id="run_plan_single",
            )
        )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["_task_plan_id"], plan["plan_id"])
        self.assertEqual(requests[0]["_task_plan_mode"], "agent_managed")
        self.assertIn("【任务计划连续执行】", requests[0]["prompt"])
        self.assertEqual(
            [event.type for event in events],
            ["tool_call_result", "tool_call_result", "text_delta", "done"],
        )
        stored = store.read(plan["plan_id"])
        self.assertEqual(stored["status"], "completed")
        self.assertTrue(all(step["status"] == "completed" for step in stored["steps"]))

    def test_stream_plan_rejects_cross_conversation_execution_without_mutation(self) -> None:
        _, root = self.make_root()
        store = PlanStore(root, "alice")
        plan = store.create(
            normalize_plan(
                title="A 对话计划",
                description="不能挂到 B 对话执行",
                user="alice",
                source="web",
                session_id="conversation-a",
                steps=[{
                    "step_id": "step_1",
                    "title": "执行",
                    "description": "执行",
                    "critical": True,
                }],
            )
        )
        service = WebRunService(root, event_source=lambda *_args, **_kwargs: iter(()))

        with self.assertRaisesRegex(WebServiceError, "不属于当前对话空间"):
            service.stream_plan(
                "alice",
                "conversation-b",
                plan["plan_id"],
                cancel_event=threading.Event(),
                run_id="run_cross_space",
                source="web",
            )

        stored = store.read(plan["plan_id"])
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(stored["session_id"], "conversation-a")

    def test_task_list_isolated_by_source_and_optional_conversation(self) -> None:
        _, root = self.make_root()
        store = PlanStore(root, "alice")

        def create(title: str, source: str, session_id: str) -> dict[str, Any]:
            return store.create(
                normalize_plan(
                    title=title,
                    description=title,
                    user="alice",
                    source=source,
                    session_id=session_id,
                    steps=[
                        {
                            "step_id": "step_1",
                            "title": "执行",
                            "description": "执行",
                            "critical": True,
                        }
                    ],
                )
            )

        web_a = create("Web A", "web", "session-a")
        web_b = create("Web B", "web", "session-b")
        app_a = create("App A", "app", "session-a")
        service = WebRunService(root)

        web_all = service.tasks("alice", source="web")
        self.assertEqual({item["plan_id"] for item in web_all["plans"]}, {web_a["plan_id"], web_b["plan_id"]})
        web_session = service.tasks("alice", source="web", session_id="session-a")
        self.assertEqual([item["plan_id"] for item in web_session["plans"]], [web_a["plan_id"]])
        app_session = service.tasks("alice", source="app", session_id="session-a")
        self.assertEqual([item["plan_id"] for item in app_session["plans"]], [app_a["plan_id"]])

        app = create_app(service=service)
        response = self.request(
            app,
            "GET",
            "/api/users/alice/tasks?source=web&session_id=session-a",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [item["plan_id"] for item in response.json()["plans"]],
            [web_a["plan_id"]],
        )

    def test_plan_creation_requires_scoped_session_and_ignores_body_scope(self) -> None:
        _, root = self.make_root()
        reserve_session(root, "alice", "web", "session-a")
        reserve_session(root, "alice", "web", "session-b")
        reserve_session(root, "alice", "app", "session-a")
        app = create_app(service=WebRunService(root))

        missing_scope = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/plans",
            json={
                "title": "没有作用域的计划",
                "description": "必须拒绝",
                "session_id": "session-a",
                "source": "app",
                "steps": [{
                    "step_id": "step_1",
                    "title": "执行",
                    "description": "执行",
                }],
            },
        )
        self.assertEqual(missing_scope.status_code, 400, missing_scope.text)

        created = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/plans?source=web&session_id=session-a",
            json={
                "title": "A 空间计划",
                "description": "只能属于 A",
                # Body scope is untrusted and must not redirect ownership.
                "session_id": "session-b",
                "source": "app",
                "steps": [{
                    "step_id": "step_1",
                    "title": "执行",
                    "description": "执行",
                }],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        plan = created.json()["plan"]
        self.assertEqual(plan["source"], "web")
        self.assertEqual(plan["session_id"], "session-a")

        in_a = self.request(
            app,
            "GET",
            "/api/users/alice/tasks?source=web&session_id=session-a",
        )
        in_b = self.request(
            app,
            "GET",
            "/api/users/alice/tasks?source=web&session_id=session-b",
        )
        in_app = self.request(
            app,
            "GET",
            "/api/users/alice/tasks?source=app&session_id=session-a",
        )
        self.assertEqual([item["plan_id"] for item in in_a.json()["plans"]], [plan["plan_id"]])
        self.assertEqual(in_b.json()["plans"], [])
        self.assertEqual(in_app.json()["plans"], [])

        cross_space = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/edit?source=web&session_id=session-b",
            json={"revision": plan["revision"], "title": "越权修改"},
        )
        self.assertEqual(cross_space.status_code, 400, cross_space.text)

    def test_plan_pause_command_uses_latest_disk_state_without_revision(self) -> None:
        _, root = self.make_root()
        store = PlanStore(root, "alice")
        plan = store.create(
            normalize_plan(
                title="可暂停计划",
                description="验证无 revision 指令",
                user="alice",
                source="web",
                session_id="web",
                status="running",
                steps=[
                    {
                        "step_id": "step_1",
                        "title": "执行",
                        "description": "执行中",
                        "critical": True,
                    }
                ],
            )
        )
        store.update(
            plan["plan_id"], lambda current: {**current, "current_step": "step_1"}
        )
        app = create_app(service=WebRunService(root))

        response = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/actions/pause?source=web&session_id=web",
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["plan"]["status"], "paused")
        self.assertEqual(store.read(plan["plan_id"])["status"], "paused")

    def test_plan_edit_and_retry_endpoints_use_revision_and_preserve_completed(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": False}}),
            "utf-8",
        )
        store = PlanStore(root, "alice")
        plan = store.create(
            normalize_plan(
                title="待修正计划",
                description="旧描述",
                user="alice",
                source="web",
                session_id="s1",
                status="paused",
                steps=[
                    {
                        "step_id": "step_1",
                        "title": "已完成",
                        "description": "不能修改",
                        "status": "completed",
                        "result": {"ok": True},
                        "critical": True,
                    },
                    {
                        "step_id": "step_2",
                        "title": "失败步骤",
                        "description": "等待重试",
                        "status": "failed",
                        "depends_on": ["step_1"],
                        "error": {"message": "旧错误"},
                        "finished_at": "2026-08-22T01:00:00+00:00",
                        "critical": True,
                    },
                ],
            )
        )
        wake_count = 0

        def wake() -> None:
            nonlocal wake_count
            wake_count += 1

        app = create_app(service=WebRunService(root, plan_waker=wake))
        wrong_session_edit = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/edit?session_id=s2",
            json={"revision": plan["revision"], "description": "跨空间修改"},
        )
        self.assertEqual(wrong_session_edit.status_code, 400, wrong_session_edit.text)
        wrong_session_retry = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/steps/step_2/retry?session_id=s2",
            json={"revision": plan["revision"]},
        )
        self.assertEqual(wrong_session_retry.status_code, 400, wrong_session_retry.text)
        edited = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/edit?session_id=s1",
            json={
                "revision": plan["revision"],
                "title": "已修正计划",
                "steps": [{
                    "step_id": "step_2",
                    "tool_name": "shell",
                    "tool_arguments": {"command": "pwd"},
                    "critical": False,
                }],
            },
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        edited_plan = edited.json()["plan"]
        self.assertEqual(edited_plan["title"], "已修正计划")
        self.assertEqual(edited_plan["steps"][0]["result"], {"ok": True})
        self.assertEqual(edited_plan["steps"][1]["tool_arguments"], {"command": "pwd"})
        self.assertFalse(edited.json()["activated"])
        self.assertEqual(edited.json()["reason"], "activation_disabled")

        stale = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/edit?session_id=s1",
            json={"revision": plan["revision"], "description": "陈旧修改"},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["error"]["code"], "plan_revision_conflict")

        protected = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/edit?session_id=s1",
            json={
                "revision": edited_plan["revision"],
                "steps": [{"step_id": "step_1", "critical": False}],
            },
        )
        self.assertEqual(protected.status_code, 400, protected.text)

        retried = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/steps/step_2/retry?session_id=s1",
            json={"revision": edited_plan["revision"]},
        )
        self.assertEqual(retried.status_code, 200, retried.text)
        retried_plan = retried.json()["plan"]
        self.assertEqual(retried_plan["status"], "paused")
        self.assertEqual(retried_plan["steps"][1]["status"], "pending")
        self.assertIsNone(retried_plan["steps"][1]["error"])
        self.assertEqual(retried_plan["steps"][1]["finished_at"], "")
        self.assertFalse(retried.json()["activated"])
        self.assertEqual(retried.json()["reason"], "activation_disabled")
        self.assertEqual(wake_count, 0)

    def test_plan_fix_auto_activation_wakes_only_after_approved_transition(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": False}}),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"task_plan": {"auto_retry_on_fix": True}}),
            "utf-8",
        )
        store = PlanStore(root, "alice")
        plan = store.create(normalize_plan(
            title="失败计划",
            description="等待修正",
            user="alice",
            source="web",
            session_id="s1",
            status="failed",
            steps=[{
                "step_id": "step_1",
                "title": "失败步骤",
                "description": "等待重试",
                "status": "failed",
                "error": {"message": "旧错误"},
                "critical": True,
            }],
        ))
        wake_count = 0

        def wake() -> None:
            nonlocal wake_count
            wake_count += 1

        app = create_app(service=WebRunService(root, plan_waker=wake))
        response = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan['plan_id']}/steps/step_1/retry?session_id=s1",
            json={"revision": plan["revision"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["activated"])
        self.assertEqual(response.json()["reason"], "auto_retry_on_fix")
        self.assertEqual(response.json()["plan"]["status"], "approved")
        self.assertEqual(wake_count, 1)

        edit_plan = store.create(normalize_plan(
            title="暂停计划",
            description="等待编辑",
            user="alice",
            source="web",
            session_id="s1",
            status="paused",
            auto_accept=True,
            steps=[{
                "step_id": "step_1",
                "title": "待修正步骤",
                "description": "等待编辑",
                "critical": True,
            }],
        ))
        edited = self.request(
            app,
            "PATCH",
            f"/api/users/alice/tasks/plans/{edit_plan['plan_id']}/edit?session_id=s1",
            json={"revision": edit_plan["revision"], "description": "已修正"},
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertTrue(edited.json()["activated"])
        self.assertEqual(edited.json()["reason"], "auto_accept")
        self.assertEqual(edited.json()["plan"]["status"], "approved")
        self.assertEqual(wake_count, 2)

    def test_plan_revision_endpoints_are_session_scoped_and_rollback_is_append_only(self) -> None:
        _, root = self.make_root()
        store = PlanStore(root, "alice")
        plan = store.create(
            normalize_plan(
                title="第一版",
                description="初始计划",
                user="alice",
                source="web",
                session_id="conversation-a",
                steps=[{
                    "step_id": "step_1",
                    "title": "初始步骤",
                    "description": "执行第一版",
                    "critical": True,
                }],
            )
        )
        second = store.update(
            plan["plan_id"],
            lambda current: {**current, "title": "第二版", "status": "paused"},
            note="修改为第二版",
        )
        app = create_app(service=WebRunService(root))
        base = f"/api/users/alice/tasks/plans/{plan['plan_id']}"

        denied = self.request(
            app,
            "GET",
            f"{base}/revisions?session_id=conversation-b",
        )
        self.assertEqual(denied.status_code, 400, denied.text)

        listed = self.request(
            app,
            "GET",
            f"{base}/revisions?session_id=conversation-a",
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(
            [item["revision"] for item in listed.json()["revisions"]],
            [2, 1],
        )

        viewed = self.request(
            app,
            "GET",
            f"{base}/revisions/1?session_id=conversation-a",
        )
        self.assertEqual(viewed.status_code, 200, viewed.text)
        self.assertEqual(viewed.json()["plan"]["title"], "第一版")

        secret_revision = copy.deepcopy(second)
        secret_revision["revision"] = 3
        secret_revision["steps"][0]["tool_arguments"] = {
            "authorization": "Bearer example-sensitive-value",
            "apiKey": "synthetic-api-key-value",
            "accessToken": "synthetic-access-token-value",
            "refreshToken": "synthetic-refresh-token-value",
            "sessionSecret": "synthetic-session-secret-value",
            "api-key": "synthetic-hyphen-key-value",
            "nested": {
                "Authorization": "synthetic-nested-authorization-value",
                "keep": "safe-nested-value",
            },
            "command": "safe-command",
        }
        secret_revision["steps"][0]["result"] = "Bearer example-sensitive-value"
        database = sqlite3.connect(store.path)
        try:
            database.execute(
                "UPDATE task_plans SET revision=3 WHERE plan_id=?",
                (plan["plan_id"],),
            )
            database.execute(
                """
                UPDATE task_plan_steps
                SET tool_arguments_json=?, result_json=?
                WHERE plan_id=? AND step_id='step_1'
                """,
                (
                    json.dumps(secret_revision["steps"][0]["tool_arguments"]),
                    json.dumps(secret_revision["steps"][0]["result"]),
                    plan["plan_id"],
                ),
            )
            database.execute(
                """
                INSERT INTO task_plan_revisions(
                    plan_id, revision, plan_json, note, created_at
                ) VALUES(?, 3, ?, 'token=old-sensitive', ?)
                """,
                (
                    plan["plan_id"],
                    json.dumps(secret_revision, ensure_ascii=False),
                    secret_revision["updated_at"],
                ),
            )
            database.commit()
        finally:
            database.close()
        secret_view = self.request(
            app,
            "GET",
            f"{base}/revisions/3?session_id=conversation-a",
        )
        self.assertEqual(secret_view.status_code, 200, secret_view.text)
        secret_step = secret_view.json()["plan"]["steps"][0]
        self.assertEqual(secret_step["tool_arguments"]["authorization"], "***")
        self.assertEqual(secret_step["tool_arguments"]["apiKey"], "***")
        self.assertEqual(secret_step["tool_arguments"]["accessToken"], "***")
        self.assertEqual(secret_step["tool_arguments"]["refreshToken"], "***")
        self.assertEqual(secret_step["tool_arguments"]["sessionSecret"], "***")
        self.assertEqual(secret_step["tool_arguments"]["api-key"], "***")
        self.assertEqual(
            secret_step["tool_arguments"]["nested"]["Authorization"], "***"
        )
        self.assertEqual(
            secret_step["tool_arguments"]["nested"]["keep"], "safe-nested-value"
        )
        self.assertEqual(secret_step["tool_arguments"]["command"], "safe-command")
        self.assertEqual(secret_step["result"], "***")

        listed_secret = self.request(
            app,
            "GET",
            f"{base}/revisions?session_id=conversation-a",
        )
        self.assertEqual(listed_secret.status_code, 200, listed_secret.text)
        self.assertEqual(listed_secret.json()["revisions"][0]["note"], "***")

        tasks = self.request(app, "GET", "/api/users/alice/tasks")
        self.assertEqual(tasks.status_code, 200, tasks.text)
        self.assertNotIn("example-sensitive-value", tasks.text)
        task_step = tasks.json()["plans"][0]["steps"][0]
        self.assertEqual(task_step["tool_arguments"]["authorization"], "***")
        self.assertEqual(task_step["result"], "***")

        rolled_back = self.request(
            app,
            "POST",
            f"{base}/rollback?session_id=conversation-a",
            json={"revision": 1, "current_revision": 3},
        )
        self.assertEqual(rolled_back.status_code, 200, rolled_back.text)
        rolled_plan = rolled_back.json()["plan"]
        self.assertEqual(rolled_plan["revision"], 4)
        self.assertEqual(rolled_plan["title"], "第一版")
        self.assertEqual(rolled_plan["status"], second["status"])
        self.assertEqual(store.get_revision(plan["plan_id"], 2)["title"], "第二版")
        self.assertEqual(
            [item["revision"] for item in store.list_revisions(plan["plan_id"])],
            [4, 3, 2, 1],
        )

        stale_rollback = self.request(
            app,
            "POST",
            f"{base}/rollback?session_id=conversation-a",
            json={"revision": 2, "current_revision": 3},
        )
        self.assertEqual(stale_rollback.status_code, 409, stale_rollback.text)

        running = store.update(
            plan["plan_id"],
            lambda current: {**current, "status": "running"},
        )
        running_rollback = self.request(
            app,
            "POST",
            f"{base}/rollback?session_id=conversation-a",
            json={"revision": 1, "current_revision": running["revision"]},
        )
        self.assertEqual(running_rollback.status_code, 400, running_rollback.text)
        self.assertIn("只能在 pending/paused/failed 状态回滚", running_rollback.text)
        self.assertEqual(store.read(plan["plan_id"])["status"], "running")

        missing = self.request(
            app,
            "GET",
            f"{base}/revisions/99?session_id=conversation-a",
        )
        self.assertEqual(missing.status_code, 404, missing.text)

    def test_missing_plan_mutation_endpoints_return_not_found(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        plan_id = "plan_missing"

        update = self.request(
            app,
            "PUT",
            f"/api/users/alice/tasks/plans/{plan_id}?session_id=session-a",
            json={},
        )
        self.assertEqual(update.status_code, 405, update.text)

        pause = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan_id}/actions/pause?session_id=session-a",
        )
        self.assertEqual(pause.status_code, 404, pause.text)

        delete = self.request(
            app,
            "DELETE",
            f"/api/users/alice/tasks/plans/{plan_id}?session_id=session-a",
        )
        self.assertEqual(delete.status_code, 404, delete.text)

    def test_knowledge_api_hides_and_protects_kemo_graph_storage(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1}),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"schema_version": 1, "knowledge": {}}),
            "utf-8",
        )
        scope_roots = {
            "user": root / "users" / "alice" / "knowledge",
            "shared": root / "knowledge" / "share",
            "global": root / "knowledge" / "global",
        }
        for scope, base in scope_roots.items():
            base.mkdir(parents=True)
            (base / f"{scope}.md").write_text(f"# {scope}", "utf-8")
            runtime = base / "kemo-graph-storage"
            (runtime / "content" / "markdown").mkdir(parents=True)
            (runtime / "manifest.json").write_text('{"runtime": true}', "utf-8")
            (runtime / "content" / "markdown" / "derived.md").write_text(
                "RUNTIME_DERIVED_CONTENT",
                "utf-8",
            )

        app = create_app(service=WebRunService(root))
        listed = self.request(app, "GET", "/api/users/alice/knowledge")
        self.assertEqual(listed.status_code, 200, listed.text)
        payload = listed.json()
        self.assertEqual(payload["summary"]["documents"], 3)
        self.assertEqual(
            {item["relative_path"] for item in payload["documents"]},
            {"user.md", "shared.md", "global.md"},
        )
        self.assertNotIn("kemo-graph-storage", listed.text)
        self.assertNotIn("RUNTIME_DERIVED_CONTENT", listed.text)

        for scope, base in scope_roots.items():
            endpoint = f"/api/users/alice/knowledge/{scope}/document"
            read = self.request(
                app,
                "GET",
                endpoint,
                params={"path": "kemo-graph-storage/manifest.json"},
            )
            self.assertEqual(read.status_code, 400, read.text)
            create = self.request(
                app,
                "PUT",
                endpoint,
                params={"path": "kemo-graph-storage/new.md"},
                json={"content": "blocked"},
            )
            self.assertEqual(create.status_code, 400, create.text)
            delete = self.request(
                app,
                "DELETE",
                endpoint,
                params={"path": "kemo-graph-storage/manifest.json"},
            )
            self.assertEqual(delete.status_code, 400, delete.text)
            move_into = self.request(
                app,
                "PATCH",
                endpoint,
                params={
                    "path": f"{scope}.md",
                    "new_path": "kemo-graph-storage/moved.md",
                },
            )
            self.assertEqual(move_into.status_code, 400, move_into.text)
            move_out = self.request(
                app,
                "PATCH",
                endpoint,
                params={
                    "path": "kemo-graph-storage/manifest.json",
                    "new_path": "escaped.json",
                },
            )
            self.assertEqual(move_out.status_code, 400, move_out.text)

            self.assertTrue((base / f"{scope}.md").is_file())
            self.assertEqual(
                (base / "kemo-graph-storage" / "manifest.json").read_text("utf-8"),
                '{"runtime": true}',
            )

    def test_important_memory_lifecycle_read_and_write_preserve_invalidity(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text('{"schema_version": 1}', "utf-8")
        service = WebRunService(root)
        app = create_app(service=service)
        store = MemoryStore(root, "alice", {})
        store.create_fragment("seven_days", "source.md", "source fact")
        store.set_important_view_sources(["source.md"])
        saved = service.update_important_memory("alice", "old profile")
        self.assertEqual(saved["lifecycle"]["status"], "valid")
        store.edit_fragment("seven_days", "source.md", "changed fact")
        endpoint = "/api/users/alice/memory/important"
        response = self.request(app, "GET", endpoint)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["lifecycle"]["reason_codes"], ["source_changed"])
        self.assertTrue(response.json()["lifecycle"]["prompt_eligible"])
        self.assertEqual(response.json()["lifecycle"]["injection_mode"], "warning")
        self.assertEqual(response.json()["content"], "old profile")
        updated = self.request(app, "PUT", endpoint, json={"content": "manual edit"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["lifecycle"]["status"], "invalid")
        self.assertEqual(updated.json()["content"], "manual edit")
        store.set_important_view_sources(["source.md"])
        self.assertEqual(service.important_memory("alice")["lifecycle"]["status"], "valid")

    def test_important_refresh_is_per_profile_and_requires_a_committed_view(self) -> None:
        from cron.system_tasks import execute_memory_review
        from types import SimpleNamespace
        from plugins.memory_manage.important_view import apply_important_memory_view

        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text("schema_version: 1", "utf-8")
        service = WebRunService(root)
        app = create_app(root=root, service=service)
        endpoint = "/api/users/alice/memory/important"
        store = MemoryStore(root, "alice", {})
        store.create_fragment("seven_days", "source.md", "fact")
        before = store.load_all()
        service.update_important_memory("alice", "previous")
        started, finish = threading.Event(), threading.Event()
        calls = []

        def run(agent, payload, **kwargs):
            calls.append((agent, payload))
            started.set()
            assert finish.wait(5)
            if len(calls) == 1:
                raise RuntimeError("private provider error")
            if len(calls) == 2:
                update = {"featured": []}  # A receipt alone must not imply a commit.
            else:
                update = apply_important_memory_view(root, "alice", {}, "new profile", [
                    {"tier": "seven_days", "filename": "source.md"},
                ])
            return SimpleNamespace(data={}, metadata={"important_memory_update": update})

        def wait_for_finish():
            for _ in range(250):
                snapshot = service.important_memory("alice")
                if snapshot["lifecycle"]["refresh_status"] != "running":
                    return snapshot
                time.sleep(0.02)
            self.fail("refresh did not finish")

        with patch("cron.system_tasks.AgentRunner", return_value=SimpleNamespace(run=run)):
            response = self.request(app, "POST", endpoint + "/refresh")
            self.assertEqual(response.status_code, 202, response.text)
            self.assertTrue(started.wait(3))
            try:
                self.assertEqual(calls, [("memory_temporary_important", {"trigger": "periodic_scan"})])
                old = self.request(app, "GET", endpoint).json()
                self.assertEqual(old["content"], "previous")
                self.assertEqual(old["lifecycle"]["refresh_status"], "running")
                self.assertFalse(self.request(app, "POST", endpoint + "/refresh").json()["started"])
                scheduled = execute_memory_review(root, "alice", trigger="periodic_scan", config={},
                                                  provider_factory=lambda _: None, cancel_event=None, task_id="cron")
                self.assertEqual(scheduled["status"], "skipped")
                self.assertEqual(service.important_memory("bob")["lifecycle"]["refresh_status"], "idle")
                self.assertEqual(len(calls), 1)
            finally:
                finish.set()
            for _ in range(2):
                failed = wait_for_finish()
                self.assertEqual(failed["lifecycle"]["refresh_status"], "failed")
                self.assertNotIn("private provider error", str(failed))
                self.assertEqual(failed["content"], "previous")
                self.assertTrue(service.refresh_important_memory("alice")["started"])
            done = wait_for_finish()
        self.assertEqual(done["lifecycle"]["refresh_status"], "completed")
        self.assertEqual(done["content"].strip(), "new profile")
        self.assertEqual(store.load_important_view_sources(), {"source.md"})
        self.assertEqual(store.load_all(), before)

    def test_important_memory_lifecycle_distinguishes_empty_legacy_and_disabled(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config/global_config.yaml").write_text('{"schema_version": 1}', "utf-8")
        service = WebRunService(root)
        legacy = service.update_important_memory("alice", "legacy profile")
        self.assertEqual(legacy["lifecycle"]["status"], "untracked")
        with patch("web.services.memory.load_config", return_value={"memory": {"important_memory_max_chars": 0}}):
            disabled = service.important_memory("alice")["lifecycle"]
        self.assertEqual(disabled["status"], "untracked")
        self.assertFalse(disabled["prompt_eligible"])
        (root / "users/alice/memory_temporary_important.md").write_text(" \n", "utf-8")
        self.assertEqual(service.important_memory("alice")["lifecycle"]["status"], "empty")

    def test_important_memory_write_uses_output_limit_not_prompt_budget(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "memory": {
                        "important_memory_max_chars": 4,
                        "important_memory_output_max_chars": 8,
                    },
                }
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps({"schema_version": 1}),
            "utf-8",
        )
        app = create_app(service=WebRunService(root))

        accepted = self.request(
            app,
            "PUT",
            "/api/users/alice/memory/important",
            json={"content": "12345678"},
        )
        rejected = self.request(
            app,
            "PUT",
            "/api/users/alice/memory/important",
            json={"content": "123456789"},
        )

        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["content"], "12345678")
        self.assertEqual(rejected.status_code, 400, rejected.text)

    def test_user_task_page_excludes_system_cron_execution_records(self) -> None:
        _, root = self.make_root()
        CronStore(root, "__system__", system=True).create(normalize_task(
            task_id="expand_update",
            title="拓展模块数据采集",
            prompt="",
            user="",
            type="recurring",
            interval_seconds=60,
            next_run_at="2026-10-01T09:00:00+08:00",
            exec_mode="system",
            action="expand_update",
        ))
        store = LogStore(root, retention_days=0)
        store.append_cron({
            "executed_at": "2026-10-01T08:00:00+08:00",
            "user": "alice",
            "task_id": "cron_user_record",
            "status": "success",
            "duration_ms": 1,
            "result": {"scope": "user"},
        })
        store.append_cron_records([
            {
                "executed_at": "2026-10-02T09:00:00+08:00",
                "user": "__system__",
                "task_id": "expand_update",
                "status": "success",
                "duration_ms": 1,
                "result": {"scope": "system"},
            },
            *[
              {
                "executed_at": f"2026-10-02T09:{index // 60:02d}:{index % 60:02d}+08:00",
                "user": "alice",
                "task_id": "expand_update",
                "status": "success",
                "duration_ms": 1,
                "result": {"scope": "system-user", "index": index},
              }
              for index in range(100)
            ],
        ])
        app = create_app(service=WebRunService(root))

        response = self.request(app, "GET", "/api/users/alice/tasks")

        self.assertEqual(response.status_code, 200, response.text)
        cron_executions = [
            item for item in response.json()["executions"] if item["kind"] == "cron"
        ]
        self.assertEqual(len(cron_executions), 1)
        self.assertEqual(cron_executions[0]["task_id"], "cron_user_record")
        self.assertTrue(cron_executions[0]["user_defined"])

    def test_editable_web_resource_apis_are_scoped_and_validated(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"schema_version": 1, "tools": {"enabled": True},
                        "provider_security": {"allowed_hosts": ["example.test"]}}), "utf-8"
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "chat",
                        "base_url": "https://example.test/v1",
                        "model": "test",
                        "api_key": "keep-secret",
                    },
                }
            ),
            "utf-8",
        )
        reserve_session(root, "alice", "web", "web")
        app = create_app(service=WebRunService(root))

        plan = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/plans?source=web&session_id=web",
            json={
                "title": "Web plan",
                "description": "created by web",
                "status": "approved",
                "steps": [
                    {
                        "step_id": "step_1",
                        "title": "First",
                        "description": "Do first",
                        "critical": True,
                    }
                ],
            },
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_id = plan.json()["plan"]["plan_id"]
        paused = self.request(
            app,
            "POST",
            f"/api/users/alice/tasks/plans/{plan_id}/actions/pause?source=web&session_id=web",
        )
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json()["plan"]["status"], "paused")

        cron = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/crons",
            json={
                "title": "Hourly",
                "prompt": "run hourly",
                "type": "recurring",
                "interval_seconds": 3600,
            },
        )
        self.assertEqual(cron.status_code, 200, cron.text)
        from datetime import datetime
        from cron import schedule as cron_schedule

        fixed = datetime.fromisoformat("2026-12-28T08:00:00+08:00")
        original_as_beijing = cron_schedule._as_beijing

        def fixed_as_beijing(value=None):
            return fixed if value is None else original_as_beijing(value)

        with (
            patch("run.scheduler.cron_store.now_beijing", return_value=fixed.isoformat()),
            patch.object(cron_schedule, "_as_beijing", side_effect=fixed_as_beijing),
        ):
            weekly = self.request(
                app,
                "POST",
                "/api/users/alice/tasks/crons",
                json={
                    "title": "Weekly",
                    "prompt": "run weekly",
                    "type": "weekly",
                    "weekdays": [1, 5],
                    "times": ["09:00", "20:00"],
                    "start_date": "2026-10-01",
                    "end_date": "2026-12-31",
                    "max_runs": 4,
                },
            )
        self.assertEqual(weekly.status_code, 200, weekly.text)
        self.assertEqual(weekly.json()["cron_task"]["weekdays"], [1, 5])
        self.assertEqual(weekly.json()["cron_task"]["times"], ["09:00", "20:00"])
        self.assertEqual(weekly.json()["cron_task"]["max_runs"], 4)
        weekly_id = weekly.json()["cron_task"]["task_id"]
        single_time = self.request(
            app,
            "PUT",
            f"/api/users/alice/tasks/crons/{weekly_id}",
            json={
                "time": "12:30",
                "start_date": "",
                "end_date": "",
                "max_runs": None,
            },
        )
        self.assertEqual(single_time.status_code, 200, single_time.text)
        single_summary = single_time.json()["cron_task"]
        self.assertEqual(single_summary["time"], "12:30")
        self.assertNotIn("times", single_summary)
        self.assertNotIn("start_date", single_summary)
        self.assertNotIn("end_date", single_summary)
        self.assertNotIn("max_runs", single_summary)
        with (
            patch("run.scheduler.cron_store.now_beijing", return_value=fixed.isoformat()),
            patch.object(cron_schedule, "_as_beijing", side_effect=fixed_as_beijing),
        ):
            once = self.request(
                app,
                "PUT",
                f"/api/users/alice/tasks/crons/{weekly_id}",
                json={
                    "type": "once",
                    "next_run_at": "2026-12-30T09:00:00+08:00",
                },
            )
        self.assertEqual(once.status_code, 200, once.text)
        self.assertEqual(once.json()["cron_task"]["type"], "once")
        stored_once = CronStore(root, "alice").read(weekly_id)
        for field in ("time", "times", "weekdays", "month_days", "interval_seconds"):
            self.assertNotIn(field, stored_once)
        too_fast = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/crons",
            json={
                "title": "Too fast",
                "prompt": "x",
                "type": "recurring",
                "interval_seconds": 10,
            },
        )
        self.assertEqual(too_fast.status_code, 400)
        for once_payload in (
            {"title": "Missing once time", "prompt": "x", "type": "once"},
            {"title": "Empty once time", "prompt": "x", "type": "once", "next_run_at": ""},
        ):
            invalid_once = self.request(
                app,
                "POST",
                "/api/users/alice/tasks/crons",
                json=once_payload,
            )
            self.assertEqual(invalid_once.status_code, 400, invalid_once.text)
        outside_range_once = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/crons",
            json={
                "title": "Outside range",
                "prompt": "x",
                "type": "once",
                "next_run_at": "2026-12-30T09:00:00+08:00",
                "start_date": "2026-12-31",
                "end_date": "2026-12-31",
            },
        )
        self.assertEqual(outside_range_once.status_code, 400, outside_range_once.text)
        invalid_max_runs = self.request(
            app,
            "POST",
            "/api/users/alice/tasks/crons",
            json={
                "title": "Invalid max runs",
                "prompt": "x",
                "type": "daily",
                "time": "09:00",
                "max_runs": "abc",
            },
        )
        self.assertEqual(invalid_max_runs.status_code, 400, invalid_max_runs.text)

        put_knowledge = self.request(
            app,
            "PUT",
            "/api/users/alice/knowledge/user/document?path=notes%2Fweb.md",
            json={"content": "# Web knowledge"},
        )
        self.assertEqual(put_knowledge.status_code, 200, put_knowledge.text)
        knowledge = self.request(
            app,
            "GET",
            "/api/users/alice/knowledge/user/document?path=notes%2Fweb.md",
        )
        self.assertEqual(knowledge.json()["content"], "# Web knowledge")
        escaped_knowledge = self.request(
            app,
            "PUT",
            "/api/users/alice/knowledge/user/document?path=..%2Fescape.md",
            json={"content": "bad"},
        )
        self.assertEqual(escaped_knowledge.status_code, 400)

        memory = self.request(
            app,
            "PUT",
            "/api/users/alice/memory/item?filename=web-memory.md",
            json={"content": "remember this", "tier": "one_month"},
        )
        self.assertEqual(memory.status_code, 200, memory.text)
        self.assertEqual(memory.json()["tier"], "one_month")
        self.assertEqual(memory.json()["memory_ref"], "one_month:web-memory.md")
        fetched_memory = self.request(
            app,
            "GET",
            "/api/users/alice/memory/item?tier=one_month&filename=web-memory.md",
        )
        self.assertEqual(fetched_memory.status_code, 200, fetched_memory.text)
        self.assertEqual(fetched_memory.json()["content"], "remember this")
        self.assertEqual(fetched_memory.json()["memory_ref"], "one_month:web-memory.md")
        deleted_memory = self.request(
            app,
            "DELETE",
            "/api/users/alice/memory/item?tier=one_month&filename=web-memory.md",
        )
        self.assertEqual(deleted_memory.status_code, 200, deleted_memory.text)
        self.assertTrue(deleted_memory.json()["deleted"])
        self.assertEqual(deleted_memory.json()["tier"], "one_month")
        important = self.request(
            app,
            "PUT",
            "/api/users/alice/memory/important",
            json={"content": "important context"},
        )
        self.assertEqual(important.status_code, 200, important.text)
        deleted_important = self.request(
            app,
            "DELETE",
            "/api/users/alice/memory/important",
        )
        self.assertEqual(deleted_important.status_code, 405, deleted_important.text)
        cleared_important = self.request(
            app,
            "PUT",
            "/api/users/alice/memory/important",
            json={"content": "   "},
        )
        self.assertEqual(cleared_important.status_code, 400, cleared_important.text)
        preserved_important = self.request(
            app,
            "GET",
            "/api/users/alice/memory/important",
        )
        self.assertEqual(preserved_important.status_code, 200, preserved_important.text)
        self.assertEqual(preserved_important.json()["content"], "important context")

        upload = self.request(
            app,
            "POST",
            "/api/users/alice/files/file_upload/upload?path=folder%2Fnote.txt",
            files={"file": ("note.txt", b"hello", "text/plain")},
        )
        self.assertEqual(upload.status_code, 200, upload.text)
        moved = self.request(
            app,
            "PATCH",
            "/api/users/alice/files/file_upload/move?path=folder%2Fnote.txt&new_path=renamed.txt",
        )
        self.assertTrue(moved.json()["moved"])
        escaped_upload = self.request(
            app,
            "POST",
            "/api/users/alice/files/file_upload/upload?path=..%2Fescape.txt",
            files={"file": ("escape.txt", b"bad", "text/plain")},
        )
        self.assertEqual(escaped_upload.status_code, 400)

        patched = self.request(
            app,
            "PATCH",
            "/api/users/alice/config",
            json={
                "changes": {
                    "tools": {"enabled": False},
                    "agent_models": {
                        "default": "",
                        "cheap": "summary-test-model",
                        "reasoning": "",
                    },
                }
            },
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        stored_config = yaml.safe_load(
            (root / "users" / "alice" / "user_config.yaml").read_text("utf-8")
        )
        self.assertEqual(stored_config["provider"]["api_key"], "keep-secret")
        self.assertFalse(stored_config["tools"]["enabled"])
        self.assertEqual(stored_config["agent_models"]["cheap"], "summary-test-model")
        rejected_placeholder = self.request(
            app,
            "PATCH",
            "/api/users/alice/config",
            json={"changes": {"provider": {"api_key": "***"}}},
        )
        self.assertEqual(rejected_placeholder.status_code, 400)
        preferences = self.request(
            app,
            "PATCH",
            "/api/users/alice/preferences",
            json={"theme": "dark", "font_size": "large"},
        )
        self.assertEqual(preferences.json()["appearance"]["theme"], "dark")

    def test_completion_sound_is_user_scoped_validated_and_deletable(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        endpoint = "/api/users/alice/completion-sound"

        missing_status = self.request(app, "GET", f"{endpoint}/status")
        self.assertEqual(missing_status.status_code, 200, missing_status.text)
        self.assertFalse(missing_status.json()["available"])
        self.assertEqual(self.request(app, "GET", endpoint).status_code, 204)

        mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x08testdata"
        uploaded = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("done.mp3", mp3, "audio/mpeg")},
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        status = uploaded.json()["status"]
        self.assertTrue(status["available"])
        self.assertTrue(status["enabled"])
        self.assertEqual(status["filename"], "completion_sound.mp3")
        self.assertEqual(status["mime_type"], "audio/mpeg")
        target = root / "users" / "alice" / "completion_sound.mp3"
        self.assertEqual(target.read_bytes(), mp3)
        self.assertFalse((root / "users" / "alice" / "download" / target.name).exists())
        self.assertFalse((root / "users" / "alice" / "file_upload" / target.name).exists())

        audio = self.request(app, "GET", endpoint)
        self.assertEqual(audio.status_code, 200, audio.text)
        self.assertEqual(audio.headers["content-type"], "audio/mpeg")
        self.assertEqual(audio.content, mp3)
        self.assertEqual(audio.headers["cache-control"], "private, no-cache")
        self.assertTrue(audio.headers["etag"].startswith('W/"'))
        cached_audio = self.request(
            app,
            "GET",
            endpoint,
            headers={"If-None-Match": audio.headers["etag"]},
        )
        self.assertEqual(cached_audio.status_code, 304, cached_audio.text)
        self.assertEqual(cached_audio.content, b"")

        with patch(
            "web.services.files._play_windows_completion_sound",
            return_value="user_mp3_mci",
        ):
            mp3_fallback = self.request(app, "POST", f"{endpoint}/fallback")
        self.assertTrue(mp3_fallback.json()["played"])
        self.assertEqual(mp3_fallback.json()["mode"], "user_mp3_mci")

        wav = b"RIFF" + (4).to_bytes(4, "little") + b"WAVEdata"
        replaced = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("done.wav", wav, "audio/wav")},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertFalse(target.exists())
        self.assertEqual(
            (root / "users" / "alice" / "completion_sound.wav").read_bytes(),
            wav,
        )

        invalid_type = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("done.txt", b"not audio", "text/plain")},
        )
        self.assertEqual(invalid_type.status_code, 400, invalid_type.text)
        mismatched = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("fake.mp3", b"OggSnot-mp3", "audio/mpeg")},
        )
        self.assertEqual(mismatched.status_code, 400, mismatched.text)
        oversized = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("large.mp3", b"ID3" + b"x" * (5 * 1024 * 1024), "audio/mpeg")},
        )
        self.assertEqual(oversized.status_code, 400, oversized.text)
        self.assertTrue((root / "users" / "alice" / "completion_sound.wav").exists())

        with patch(
            "web.services.files._play_windows_completion_sound",
            return_value="user_wav",
        ) as playback:
            fallback = self.request(app, "POST", f"{endpoint}/fallback")
        self.assertEqual(fallback.status_code, 200, fallback.text)
        self.assertTrue(fallback.json()["played"])
        self.assertEqual(fallback.json()["mode"], "user_wav")
        playback.assert_called_once()
        self.assertEqual(
            playback.call_args.args[0].resolve(),
            (root / "users" / "alice" / "completion_sound.wav").resolve(),
        )

        with patch(
            "web.services.files._play_windows_completion_sound",
            return_value="",
        ):
            unsupported = self.request(app, "POST", f"{endpoint}/fallback")
        self.assertFalse(unsupported.json()["played"])
        self.assertEqual(unsupported.json()["reason"], "unsupported_host")

        deleted = self.request(app, "DELETE", endpoint)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.request(app, "GET", endpoint).status_code, 204)
        self.assertFalse(self.request(app, "GET", f"{endpoint}/status").json()["available"])
        missing_fallback = self.request(app, "POST", f"{endpoint}/fallback")
        self.assertFalse(missing_fallback.json()["played"])
        self.assertEqual(missing_fallback.json()["reason"], "not_configured")

    def test_completion_sound_terminal_fallback_is_windows_only(self) -> None:
        _, root = self.make_root()
        backend = WebRunService(root)
        backend.save_completion_sound(
            "alice",
            b"RIFF" + (4).to_bytes(4, "little") + b"WAVEdata",
            "audio/wav",
        )

        with patch("web.services.files.platform.system", return_value="Linux"):
            status = backend.completion_sound_status("alice")
            fallback = backend.play_completion_sound_fallback("alice")

        self.assertFalse(status["terminal_fallback_supported"])
        self.assertFalse(fallback["played"])
        self.assertEqual(fallback["reason"], "unsupported_host")

    def test_failure_sound_is_user_scoped_validated_and_deletable(self) -> None:
        _, root = self.make_root()
        app = create_app(service=WebRunService(root))
        endpoint = "/api/users/alice/failure-sound"

        missing_status = self.request(app, "GET", f"{endpoint}/status")
        self.assertEqual(missing_status.status_code, 200, missing_status.text)
        self.assertFalse(missing_status.json()["available"])
        self.assertEqual(self.request(app, "GET", endpoint).status_code, 204)

        mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x08failure"
        uploaded = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("failed.mp3", mp3, "audio/mpeg")},
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        status = uploaded.json()["status"]
        self.assertTrue(status["available"])
        self.assertEqual(status["filename"], "failure_sound.mp3")
        target = root / "users" / "alice" / "failure_sound.mp3"
        self.assertEqual(target.read_bytes(), mp3)
        self.assertFalse((root / "users" / "alice" / "completion_sound.mp3").exists())

        audio = self.request(app, "GET", endpoint)
        self.assertEqual(audio.status_code, 200, audio.text)
        self.assertEqual(audio.headers["content-type"], "audio/mpeg")
        self.assertEqual(audio.content, mp3)

        with patch(
            "web.services.files._play_windows_failure_sound",
            return_value="user_mp3_mci",
        ) as playback:
            fallback = self.request(app, "POST", f"{endpoint}/fallback")
        self.assertTrue(fallback.json()["played"])
        self.assertEqual(fallback.json()["mode"], "user_mp3_mci")
        playback.assert_called_once()

        invalid = self.request(
            app,
            "POST",
            endpoint,
            files={"file": ("bad.txt", b"not audio", "text/plain")},
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(target.read_bytes(), mp3)

        deleted = self.request(app, "DELETE", endpoint)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.request(app, "GET", endpoint).status_code, 204)

    def test_failure_sound_terminal_fallback_is_windows_only(self) -> None:
        _, root = self.make_root()
        backend = WebRunService(root)
        backend.save_failure_sound(
            "alice",
            b"RIFF" + (4).to_bytes(4, "little") + b"WAVEdata",
            "audio/wav",
        )

        with patch("web.services.files.platform.system", return_value="Linux"):
            status = backend.failure_sound_status("alice")
            fallback = backend.play_failure_sound_fallback("alice")
        self.assertFalse(status["terminal_fallback_supported"])
        self.assertFalse(fallback["played"])
        self.assertEqual(fallback["reason"], "unsupported_host")

    def test_failure_sound_rejects_old_symlink_before_writing_new_format(self) -> None:
        _, root = self.make_root()
        outside = root / "outside.mp3"
        outside.write_bytes(b"outside")
        link = root / "users" / "alice" / "failure_sound.mp3"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"当前环境不能创建符号链接：{exc}")
        app = create_app(service=WebRunService(root))
        wav = b"RIFF" + (4).to_bytes(4, "little") + b"WAVEdata"
        response = self.request(
            app,
            "POST",
            "/api/users/alice/failure-sound",
            files={"file": ("failed.wav", wav, "audio/wav")},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse((root / "users" / "alice" / "failure_sound.wav").exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_completion_sound_rejects_fixed_path_symlink(self) -> None:
        _, root = self.make_root()
        outside = root / "outside.mp3"
        outside.write_bytes(b"outside")
        link = root / "users" / "alice" / "completion_sound.mp3"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"当前环境不能创建符号链接：{exc}")
        app = create_app(service=WebRunService(root))
        response = self.request(
            app,
            "POST",
            "/api/users/alice/completion-sound",
            files={"file": ("done.mp3", b"ID3valid", "audio/mpeg")},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_startup_options_without_provider(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {"web": {"host": "127.0.0.1", "port": 1478, "log_level": "info"}}
            ),
            "utf-8",
        )
        import start_web

        with (
            patch.dict(os.environ, {"WEB_ACCESS_TOKEN": "offline-startup-test"}),
            patch.object(start_web, "project_root", return_value=root),
            patch.object(start_web, "_check_users", return_value=True),
            patch.object(start_web, "_can_bind", return_value=(True, "")),
            patch("uvicorn.run") as run,
        ):
            self.assertEqual(
                start_web.main(
                    [
                        "--host=0.0.0.0",
                        "--port=19000",
                        "--log-level=debug",
                        "--no-host",
                    ]
                ),
                0,
            )
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")
        self.assertEqual(run.call_args.kwargs["port"], 19000)
        self.assertEqual(run.call_args.kwargs["log_level"], "debug")

    def test_startup_uses_web_environment_defaults_and_cli_overrides(self) -> None:
        _, root = self.make_root()
        import start_web

        with (
            patch.dict(os.environ, {"WEB_HOST": "0.0.0.0", "WEB_PORT": "19001", "WEB_ACCESS_TOKEN": "offline-startup-test"}),
            patch.object(start_web, "project_root", return_value=root),
            patch.object(start_web, "_check_users", return_value=True),
            patch.object(start_web, "_can_bind", return_value=(True, "")),
            patch("uvicorn.run") as run,
        ):
            self.assertEqual(start_web.main(["--no-host"]), 0)
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")
        self.assertEqual(run.call_args.kwargs["port"], 19001)

        with (
            patch.dict(os.environ, {"WEB_HOST": "127.0.0.2", "WEB_PORT": "19002"}),
            patch.object(start_web, "project_root", return_value=root),
            patch.object(start_web, "_check_users", return_value=True),
            patch.object(start_web, "_can_bind", return_value=(True, "")),
            patch("uvicorn.run") as run,
        ):
            self.assertEqual(
                start_web.main(["--host=127.0.0.3", "--port=19003", "--no-host"]),
                0,
            )
        self.assertEqual(run.call_args.kwargs["host"], "127.0.0.3")
        self.assertEqual(run.call_args.kwargs["port"], 19003)

    def test_startup_rejects_invalid_web_port_environment(self) -> None:
        _, root = self.make_root()
        import start_web

        with (
            patch.dict(os.environ, {"WEB_PORT": "not-a-port"}),
            patch.object(start_web, "project_root", return_value=root),
            patch.object(start_web, "_check_users") as check_users,
            patch("uvicorn.run") as run,
        ):
            self.assertEqual(start_web.main(["--no-host"]), 1)
        check_users.assert_not_called()
        run.assert_not_called()

    def test_missing_terminal_and_invalid_event_become_sse_error(self) -> None:
        missing = self.request(
            create_app(
                service=require_present(FakeService(
                    events=[RunEvent(type="text_delta", content="partial")]
                ))
            ),
            "POST",
            "/api/chat",
            json={"user": "alice", "session_id": "s1", "prompt": "hello"},
        )
        parsed = self.parse_sse(missing.text)
        self.assertEqual([item[0] for item in parsed], ["text_delta", "error"])
        self.assertEqual(
            parsed[-1][1]["error"]["exception_type"], "MissingTerminalEvent"
        )
        self.assertEqual(parsed[-1][1]["error"]["request_id"], missing.headers["x-request-id"])

        invalid = FakeService(events=["bad"])  # type: ignore[list-item]
        response = self.request(
            create_app(service=require_present(invalid)),
            "POST",
            "/api/chat",
            json={"user": "alice", "session_id": "s1", "prompt": "hello"},
        )
        parsed = self.parse_sse(response.text)
        self.assertEqual(parsed[-1][0], "error")
        self.assertEqual(parsed[-1][1]["error"]["exception_type"], "InvalidRunEvent")
        self.assertEqual(parsed[-1][1]["error"]["request_id"], response.headers["x-request-id"])

    def test_observer_endpoints_return_real_sanitized_state(self) -> None:
        _, root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider_security": {"allowed_hosts": ["example.test"]},
                    "tools": {"enabled": True, "max_iterations": 4, "timeout": 10},
                    "history": {"schema_version": 3},
                    "memory": {
                        "storage_schema_version": 4,
                        "history_read_enabled": True,
                    },
                    "task_plan": {"auto_accept": False, "max_steps": 8},
                    "cron": {"enabled": True},
                    "task_cron_system": {"sense_update_rate": 12},
                    "agents": {"max_rounds": 30, "token_limit": 100000},
                }
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 9,
                    "provider": {
                        "type": "chat",
                        "base_url": "https://example.test/v1",
                        "model": "test-model",
                        "api_key": "super-secret",
                        "timeout": 45,
                        "stream": False,
                        "input_modalities": ["text", "image"],
                    },
                    "agent_models": {"default": "agent-test"},
                    "multimodal_models": {"vision": "vision-test"},
                    "multimodal_routing": {"vision": "dedicated"},
                    "knowledge": {
                        "use_shared": False,
                        "use_global": True,
                    },
                    "skills": {
                        "shared_whitelist": ["observer"],
                    },
                    "expand": {
                        "global_whitelist": [],
                        "shared_whitelist": [],
                    },
                    "perception": {"global_whitelist": ["runtime"]},
                    "plugins": {"whitelist": []},
                    "task_cron_system": {"sense_update_rate": 99},
                }
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "knowledge").mkdir()
        (root / "users" / "alice" / "knowledge" / "notes.md").write_text(
            "# Alice Notes\nprivate index", "utf-8"
        )
        (root / "knowledge" / "share").mkdir(parents=True)
        (root / "knowledge" / "share" / "team.md").write_text("# Team Shared", "utf-8")
        (root / "knowledge" / "global").mkdir()
        (root / "knowledge" / "global" / "shared.md").write_text("# Shared", "utf-8")
        (root / "sense").mkdir()
        (root / "sense" / "README.md").write_text("observer core", "utf-8")
        for module_name in ("runtime", "network"):
            module = root / "sense" / module_name
            module.mkdir()
            (module / "sense.md").write_text(module_name, "utf-8")
            (module / "data_update.py").write_text(
                "from pathlib import Path\n"
                "def update():\n"
                f"    Path('sense.md').write_text('{module_name} refreshed', encoding='utf-8')\n",
                "utf-8",
            )
            (module / "module.yaml").write_text(
                json.dumps(
                    {
                        'name': f'{module_name} display',
                        'input_file': 'sense.md',
                        'recent_update': '2026-07-19 12:00:00',
                        'health': '正常' if module_name == 'runtime' else '异常',
                        'update_script': 'data_update.py',
                        'kind': 'sense',
                        'explain': 'fixture perception',
                        'input_open': True,
                        'control_open': False,
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        broken_module = root / "sense" / "broken"
        broken_module.mkdir()
        (broken_module / "legacy.md").write_text("must not be injected", "utf-8")
        (root / "sense" / "register.py").write_text(
            "from pathlib import Path\n\n"
            "def register(registry):\n"
            "    registry.add_perception(Path(__file__).resolve().parent)\n",
            "utf-8",
        )
        shared_skills = root / "skills"
        shared_skills.mkdir()
        (shared_skills / "register.py").write_text(
            "from pathlib import Path\n\n"
            "def register(registry):\n"
            "    registry.add_skills('shared', Path(__file__).resolve().parent)\n",
            "utf-8",
        )
        for skill_name in ("observer", "filtered"):
            skill = shared_skills / skill_name
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                f"# {skill_name}\n{skill_name} description", "utf-8"
            )
        expand_roots = {
            "global": root / "expand" / "global",
            "shared": root / "expand" / "share",
            "user": root / "users" / "alice" / "expand",
        }
        for scope, expand_root in expand_roots.items():
            expand_root.mkdir(parents=True)
            if scope != "user":
                (expand_root / "register.py").write_text(
                    "from pathlib import Path\n\n"
                    "def register(registry):\n"
                    f"    registry.add_expand_root('{scope}', Path(__file__).resolve().parent)\n",
                    "utf-8",
                )
            module_name = {"global": "lights", "shared": "bridge", "user": "personal"}[
                scope
            ]
            module = expand_root / module_name
            module.mkdir()
            (module / "input_data.md").write_text(f"# {scope} data\nready", "utf-8")
            (module / "expand_control.md").write_text(
                "## 注入层\n\n可执行安全操作。\n\n"
                "## 操作层\n\n### 触发场景\n用户明确请求时。\n\n"
                "### 使用操作\n运行 start_expand.py。",
                "utf-8",
            )
            (module / "data_update.py").write_text(
                "from pathlib import Path\n"
                "def update():\n"
                f"    Path('input_data.md').write_text('# {scope} data\\nrefreshed', encoding='utf-8')\n"
                "    return {'ok': True}\n",
                "utf-8",
            )
            (module / "start_expand.py").write_text("print('ok')\n", "utf-8")
            (module / "module.yaml").write_text(
                json.dumps(
                    {
                        'name': f'{scope} display',
                        'explain': f'{scope} extension',
                        'input_open': True,
                        'input_file': 'input_data.md',
                        'health': '正常',
                        'update_script': 'data_update.py',
                        'control_open': True,
                        'control_script': 'start_expand.py',
                        'control_entry': 'expand_control.md',
                        'kind': 'expand',
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        plugin = root / "plugins" / "clock"
        plugin.mkdir(parents=True)
        clock_manifest = {
            "name": "clock",
            "description": "read time",
            "input_schema": {"type": "object", "properties": {}},
            "version": "1",
            "enabled": True,
            "entrypoint": "tool.py:run",
        }
        (plugin / 'SKILL.md').write_text('# clock\nread time\n\n', 'utf-8')
        (plugin / 'plugin.yaml').write_text(json.dumps(clock_manifest), 'utf-8')
        PlanStore(root, "alice").create(
            normalize_plan(
                title="Observer plan",
                description="safe metadata",
                user="alice",
                source="web",
                session_id="observer-session",
                steps=[
                    {
                        "step_id": "step_1",
                        "title": "Inspect",
                        "description": "read only",
                        "critical": True,
                    }
                ],
            )
        )
        CronStore(root, "alice").create(
            normalize_task(
                title="Daily check",
                prompt="do not expose this prompt",
                user="alice",
                type="daily",
                time="09:00",
                next_run_at="2026-07-20T09:00:00+08:00",
            )
        )
        card_seed(root, "observer-session", ("observer prompt", "observer response"), usage={
            "prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500,
            "estimated": False, "cached_prompt_tokens": 800, "cache_miss_tokens": 200,
            "cache_hit_rate": 0.8, "provider_request_count": 1})
        card_seed(root, "observer-app-session", ("app observer prompt", "app observer response"), source="app")
        card_seed(root, "other-session", ("old prompt", "old response"))
        memory_store = MemoryStore(root, "alice", load_config("alice", root))
        memory_store.create_fragment(
            "seven_days", "safe-memory.md", "safe memory preview"
        )
        update_fragment_metadata(
            memory_store,
            "seven_days",
            "safe-memory.md",
            weight=2,
        )
        create_user_agent_package(
            root,
            "alice",
            {
                "name": "observer_agent",
                "description": "user hot-plug agent",
                "instruction": "Return JSON.",
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
            },
        )
        app = create_app(
            service=WebRunService(
                root,
                runtime_status_provider=lambda: {
                    "state": "running",
                    "components": {"cron": {"name": "cron", "state": "running"}},
                },
            )
        )

        overview = self.request(
            app,
            "GET",
            "/api/users/alice/overview?session_id=observer-session",
        )
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.json()["counts"]["knowledge_documents"], 3)
        self.assertEqual(overview.json()["counts"]["enabled_tools"], 1)
        self.assertEqual(overview.json()["context"]["usage"]["total_tokens"], 1500)
        self.assertEqual(overview.json()["context"]["usage"]["cache_hit_rate"], 0.8)
        self.assertEqual(overview.json()["context"]["integration_count"], 1)
        self.assertEqual(overview.json()["context"]["last_seq"], 2)
        self.assertEqual(overview.json()["agents"][0]["name"], "observer_agent")
        self.assertEqual(overview.json()["agents"][0]["source"], "user")
        self.assertFalse(overview.json()["summary_cache"]["exists"])
        self.assertNotIn("must not be exposed", overview.text)
        self.assertEqual(overview.json()["runtime_host"]["state"], "running")
        context_window = overview.json()["context_window"]
        self.assertEqual(
            context_window["tokens"]["total_tokens"],
            context_window["tokens"]["system_prompt_tokens"]
            + context_window["tokens"]["context_tokens"],
        )
        self.assertEqual(
            context_window["tokens"]["capacity_tokens"],
            overview.json()["context"]["limit"],
        )
        self.assertEqual(
            context_window["tokens"]["input_limit_tokens"],
            overview.json()["context"]["limit"] - 10000,
        )
        self.assertEqual(context_window["conversation"]["cards_active"], 2)
        self.assertEqual(context_window["conversation"]["last_seq"], 2)
        self.assertEqual(context_window["conversation"]["total_tool_calls"], 0)
        self.assertEqual(context_window["knowledge"]["enabled"], 2)
        self.assertNotIn("graph_enabled", context_window["knowledge"])
        self.assertIn("connected", context_window["messages"])
        self.assertIn("expands", context_window["integrations"])
        self.assertIn("senses", context_window["integrations"])
        self.assertEqual(
            context_window["injection_policy"],
            {"expand": "dynamic", "perception": "dynamic"},
        )

        unbound_overview = self.request(app, "GET", "/api/users/alice/overview")
        self.assertEqual(unbound_overview.status_code, 200)
        self.assertIsNone(unbound_overview.json()["context"]["usage"]["cache_hit_rate"])

        app_overview = self.request(
            app,
            "GET",
            "/api/users/alice/overview?source=app&session_id=observer-app-session",
        )
        self.assertEqual(app_overview.status_code, 200, app_overview.text)
        self.assertEqual(app_overview.json()["session_id"], "observer-app-session")
        self.assertIsNone(app_overview.json()["context"]["usage"]["cache_hit_rate"])
        self.assertEqual(app_overview.json()["context_window"]["conversation"]["cards_active"], 2)
        self.assertTrue(app_overview.json()["context_snapshot"]["available"])

        runtime_status = self.request(
            app,
            "GET",
            "/api/users/alice/runtime/status?session_id=observer-session",
        )
        self.assertEqual(runtime_status.status_code, 200, runtime_status.text)
        runtime_payload = runtime_status.json()
        self.assertEqual(runtime_payload["user"], "alice")
        self.assertEqual(runtime_payload["context"]["integration_count"], 1)
        self.assertEqual(runtime_payload["tokens"]["total_tokens"], 1500)
        self.assertEqual(runtime_payload["tokens"]["request_count"], 1)
        self.assertTrue(runtime_payload["prompt"]["content"])

        app_runtime_status = self.request(
            app,
            "GET",
            "/api/users/alice/runtime/status?source=app&session_id=observer-app-session",
        )
        self.assertEqual(app_runtime_status.status_code, 200, app_runtime_status.text)
        self.assertEqual(app_runtime_status.json()["context"]["integration_count"], 1)
        self.assertTrue(app_runtime_status.json()["context"]["context_snapshot"]["available"])
        self.assertEqual(
            [item["id"] for item in runtime_payload["prompt"]["components"]],
            list(PROMPT_SECTION_ORDER),
        )
        runtime_sense = next(
            item
            for item in runtime_payload["components"]["sense"]
            if item["id"] == "runtime"
        )
        self.assertEqual(runtime_sense["name"], "runtime display")
        self.assertEqual(len(runtime_payload["components"]["expand"]), 3)
        self.assertEqual(runtime_payload["runtime_host"]["state"], "running")
        self.assertEqual(
            set(runtime_payload["congestion"]),
            {"provider", "web", "message_router"},
        )
        self.assertIn("active_requests", runtime_payload["congestion"]["provider"])
        self.assertIn("active_chats", runtime_payload["congestion"]["web"])
        self.assertIn(
            "queued_messages", runtime_payload["congestion"]["message_router"]
        )
        self.assertNotIn("api_key", runtime_status.text)
        self.assertNotIn("super-secret", runtime_status.text)
        self.assertFalse(runtime_payload["api"]["stream"])
        self.assertEqual(runtime_payload["api"]["timeout"], 45)
        self.assertEqual(runtime_payload["api"]["context_tokens"], 100000)
        self.assertEqual(runtime_payload["api"]["input_modalities"], ["text", "image"])
        self.assertEqual(runtime_payload["api"]["agent_models"], {"default": "agent-test"})
        self.assertEqual(runtime_payload["api"]["multimodal_models"], {"vision": "vision-test"})

        prompt_status = self.request(
            app,
            "GET",
            "/api/users/alice/runtime/status?session_id=observer-session&sections=summary,prompt",
        )
        self.assertEqual(prompt_status.status_code, 200, prompt_status.text)
        prompt_payload = prompt_status.json()
        self.assertEqual(
            set(prompt_payload["included_sections"]),
            {"summary", "prompt"},
        )
        self.assertTrue(prompt_payload["prompt"]["content"])
        self.assertEqual(prompt_payload["context"]["integration_count"], 1)
        self.assertEqual(prompt_payload["tokens"]["total_tokens"], 0)
        self.assertEqual(prompt_payload["components"], {"sense": [], "expand": []})
        self.assertEqual(prompt_payload["system_cron"]["tracking"], "not_requested")

        token_status = self.request(
            app,
            "GET",
            "/api/users/alice/runtime/status?session_id=observer-session&sections=summary,tokens",
        )
        self.assertEqual(token_status.status_code, 200, token_status.text)
        token_payload = token_status.json()
        self.assertEqual(
            set(token_payload["included_sections"]),
            {"summary", "tokens"},
        )
        self.assertEqual(token_payload["tokens"]["total_tokens"], 1500)
        self.assertEqual(token_payload["tokens"]["request_count"], 1)
        totals = token_payload["tokens"]
        self.assertEqual(len(totals["hourly"]), 24)
        self.assertEqual(totals["trend"], [
            hour["sent_tokens"] + hour["received_tokens"] for hour in totals["hourly"]
        ])
        for key in ("sent_tokens", "received_tokens", "cached_tokens", "request_count"):
            self.assertEqual(sum(hour[key] for hour in totals["hourly"]), totals[key])
        self.assertEqual(token_payload["prompt"]["content"], "")
        self.assertEqual(token_payload["runtime_host"]["state"], "not_requested")
        tokens_only = self.request(
            app, "GET",
            "/api/users/alice/runtime/status?session_id=observer-session&sections=tokens",
        )
        self.assertEqual(tokens_only.status_code, 200, tokens_only.text)
        self.assertFalse(tokens_only.json()["context"]["available"])
        self.assertIsNone(tokens_only.json()["context"]["compression_threshold"])

        store = CardStore(root, "alice")
        with store.db(write=True) as db:
            row = db.execute("SELECT integration_id,record_json FROM card_integrations WHERE session_key=?", ('["web","other-session"]',)).fetchone()
            saved = json.loads(row["record_json"])
            saved["usage"] = {"cached_prompt_tokens": 99, "cache_miss_tokens": 1}
            db.execute("UPDATE card_integrations SET record_json=? WHERE integration_id=?", (json.dumps(saved), row["integration_id"]))
        other_overview = self.request(
            app, "GET", "/api/users/alice/overview?session_id=other-session"
        )
        self.assertEqual(other_overview.status_code, 200)
        self.assertEqual(other_overview.json()["context"]["usage"]["cache_hit_rate"], 0.99)

        tasks = self.request(app, "GET", "/api/users/alice/tasks")
        self.assertEqual(len(tasks.json()["plans"]), 1)
        self.assertEqual(len(tasks.json()["cron_tasks"]), 1)
        self.assertTrue(tasks.json()["cron_tasks"][0]["user_defined"])
        self.assertFalse(
            WebRunService._cron_summary({"exec_mode": "system"})["user_defined"]
        )
        self.assertNotIn("do not expose", tasks.text)
        cron_task_id = tasks.json()["cron_tasks"][0]["task_id"]
        cron_detail = self.request(
            app,
            "GET",
            f"/api/users/alice/tasks/crons/{cron_task_id}",
        )
        self.assertEqual(cron_detail.status_code, 200, cron_detail.text)
        self.assertEqual(
            cron_detail.json()["cron_task"]["prompt"],
            "do not expose this prompt",
        )
        self.assertEqual(cron_detail.json()["cron_task"]["exec_mode"], "agent")
        self.assertNotIn(
            "prompt",
            WebRunService._cron_detail(
                {"task_id": "system", "exec_mode": "system", "prompt": "internal"}
            ),
        )
        self.assertEqual(
            WebRunService._cron_detail(
                {
                    "task_id": "secret",
                    "exec_mode": "agent",
                    "prompt": "Authorization: Bearer abcdefghijklmnop",
                }
            )["prompt"],
            "***",
        )

        knowledge = self.request(app, "GET", "/api/users/alice/knowledge")
        self.assertEqual(knowledge.json()["summary"]["user_documents"], 1)
        self.assertEqual(knowledge.json()["summary"]["shared_documents"], 1)
        self.assertEqual(knowledge.json()["summary"]["global_documents"], 1)
        self.assertEqual(
            [item["scope"] for item in knowledge.json()["documents"]],
            ["user", "shared", "global"],
        )
        self.assertEqual(
            [item["active_for_main_agent"] for item in knowledge.json()["documents"]],
            [True, False, True],
        )
        self.assertEqual(
            knowledge.json()["source_policy"]["knowledge"]["effective_scopes"],
            ["user", "global"],
        )
        self.assertNotIn("extensions", knowledge.json())
        self.assertNotIn("kemo_graph", knowledge.json()["source_policy"])
        self.assertNotIn("private index", knowledge.text)

        skills = self.request(app, "GET", "/api/users/alice/skills")
        self.assertEqual(skills.json()["tools"][0]["name"], "clock")
        self.assertEqual(skills.json()["prompt_summary"]["registered"], 2)
        self.assertEqual(skills.json()["prompt_summary"]["active"], 1)
        self.assertNotIn("project", skills.text)

        expands = self.request(app, "GET", "/api/users/alice/expand")
        self.assertEqual(expands.status_code, 200)
        self.assertEqual(expands.json()["summary"]["total"], 3)
        self.assertEqual(expands.json()["status_summary"]["enabled"], 3)
        self.assertEqual(expands.json()["status_summary"]["healthy"], 3)
        self.assertEqual(expands.json()["injection"]["injected_items"], 3)
        self.assertGreater(expands.json()["injection"]["estimated_tokens"], 0)
        expand_items = {
            item["id"]: item
            for group in expands.json()["expands"]
            for item in group["items"]
        }
        lights = expand_items["global:lights"]
        self.assertEqual(lights["display_name"], "global display")
        self.assertEqual(lights["collected_markdown"], "# global data\nready")
        self.assertEqual(lights["control_injection_markdown"], "可执行安全操作。")
        self.assertIn("用户明确请求时", lights["control_operation_markdown"])
        self.assertIn("[global:lights]", lights["injected_markdown"])
        self.assertTrue(lights["whitelisted"])
        self.assertTrue(lights["open_control"])
        self.assertIn("# global data\nready", lights["data_injected_markdown"])
        self.assertNotIn("可执行安全操作", lights["data_injected_markdown"])
        self.assertEqual(
            lights["data_injected_tokens"], estimate_text_tokens(lights["data_injected_markdown"]),
        )
        data_preview = expands.json()["injection"]["data_content"]
        self.assertEqual(
            data_preview,
            "\n\n".join(item["data_injected_markdown"] for item in expand_items.values() if item["data_injected_markdown"]),
        )
        self.assertNotIn("可执行安全操作", data_preview)
        self.assertEqual(
            expands.json()["injection"]["data_estimated_tokens"], estimate_text_tokens(data_preview),
        )

        # 注入预览必须逐块对齐真实注入文本。旧实现用累加游标自行拼片段，
        # 其片段比真实片段少框架头部行，第 2 块起会渲染出前一块的尾部。
        # 这里对全部已注入模块逐一校验，而不是只看第一个。
        injected_expands = [
            item for item in expand_items.values() if item["injected_markdown"]
        ]
        self.assertGreaterEqual(len(injected_expands), 2)
        expand_injection_content = expands.json()["injection"]["content"]
        for item in injected_expands:
            self.assertTrue(
                item["injected_markdown"].startswith(f"[{item['id']}]\n"),
                item["id"],
            )
            self.assertEqual(
                item["injected_tokens"],
                estimate_text_tokens(item["injected_markdown"]),
            )
            self.assertGreater(item["injected_tokens"], 0)
            self.assertIn(item["injected_markdown"], expand_injection_content)
        self.assertEqual(
            expand_injection_content,
            "\n\n".join(item["injected_markdown"] for item in injected_expands),
        )

        refreshed_expand = self.request(
            app, "POST", "/api/users/alice/expand/global/lights/refresh"
        )
        self.assertEqual(refreshed_expand.status_code, 200)
        self.assertTrue(refreshed_expand.json()["updated"])
        self.assertIn(
            "refreshed", refreshed_expand.json()["item"]["collected_markdown"]
        )
        self.assertEqual(
            refreshed_expand.json()["item"]["runtime"]["update"]["status"],
            "completed",
        )

        disabled_expand = self.request(
            app,
            "PATCH",
            "/api/users/alice/expand/global/lights/enabled",
            json={"enabled": False},
        )
        self.assertEqual(disabled_expand.status_code, 200)
        self.assertEqual(disabled_expand.json()["whitelist"], ["__kemo_none__"])
        self.assertFalse(
            next(
                item
                for group in self.request(app, "GET", "/api/users/alice/expand").json()[
                    "expands"
                ]
                if group["scope"] == "global"
                for item in group["items"]
                if item["name"] == "lights"
            )["whitelisted"]
        )
        enabled_expand = self.request(
            app,
            "PATCH",
            "/api/users/alice/expand/global/lights/enabled",
            json={"enabled": True},
        )
        self.assertEqual(enabled_expand.status_code, 200)
        self.assertEqual(enabled_expand.json()["whitelist"], [])
        self.assertEqual(
            self.request(
                app,
                "PATCH",
                "/api/users/alice/expand/user/personal/enabled",
                json={"enabled": False},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.request(
                app, "DELETE", "/api/users/alice/expand/global/lights"
            ).status_code,
            400,
        )
        deleted_expand = self.request(
            app, "DELETE", "/api/users/alice/expand/user/personal"
        )
        self.assertEqual(deleted_expand.status_code, 200)
        self.assertTrue(deleted_expand.json()["deleted"])
        self.assertFalse((root / "users" / "alice" / "expand" / "personal").exists())

        sense = self.request(app, "GET", "/api/users/alice/sense")
        self.assertTrue(sense.json()["core_available"])
        self.assertEqual(
            [item["layer"] for item in sense.json()["sources"]],
            ["global", "global", "global"],
        )
        self.assertEqual(sense.json()["summary"]["global"], 3)
        self.assertEqual(sense.json()["summary"]["enabled"], 1)
        self.assertEqual(sense.json()["summary"]["healthy"], 1)
        self.assertEqual(sense.json()["summary"]["unhealthy"], 2)
        self.assertEqual(sense.json()["summary"]["invalid"], 1)
        self.assertEqual(sense.json()["core_files"], 2)
        self.assertEqual(sense.json()["summary"]["registered_data"], 2)
        self.assertEqual(sense.json()["summary"]["injected_data"], 1)
        self.assertTrue(sense.json()["injection"]["enabled"])
        self.assertEqual(sense.json()["injection"]["injected_items"], 1)
        self.assertGreater(sense.json()["injection"]["estimated_tokens"], 0)
        self.assertEqual(
            sense.json()["injection"]["source_files"],
            ["sense/runtime/sense.md"],
        )
        self.assertEqual(
            {item["id"]: item["status"] for item in sense.json()["sources"]},
            {"broken": "invalid", "network": "filtered", "runtime": "active"},
        )
        runtime_source = next(
            item for item in sense.json()["sources"] if item["id"] == "runtime"
        )
        self.assertEqual(runtime_source["display_name"], "runtime display")
        self.assertEqual(runtime_source["data_md"], "sense.md")
        self.assertEqual(runtime_source["recent_update"], "2026-07-19 12:00:00")
        self.assertEqual(runtime_source["health"], "正常")
        self.assertEqual(runtime_source["value_preview"], "runtime")
        self.assertEqual(runtime_source["collected_markdown"], "runtime")
        self.assertTrue(runtime_source["injected_markdown"].startswith("[runtime]\n"))
        self.assertIn("runtime", runtime_source["injected_markdown"])
        self.assertTrue(runtime_source["whitelisted"])
        self.assertEqual(runtime_source["update_interval"], "每 12 秒")
        self.assertEqual(runtime_source["update_interval_seconds"], 12)
        self.assertTrue(runtime_source["valid"])
        broken_source = next(
            item for item in sense.json()["sources"] if item["id"] == "broken"
        )
        self.assertFalse(broken_source["enabled"])
        self.assertFalse(broken_source["valid"])
        self.assertEqual(broken_source["health"], "异常")
        self.assertIn("module.yaml", broken_source["error"])
        self.assertNotIn("must not be injected", sense.text)
        self.assertNotIn('"project"', sense.text)
        injection_content = sense.json()["injection"]["content"]
        self.assertTrue(injection_content.startswith("[runtime]\n"))
        self.assertIn("sense/runtime/sense.md", injection_content)
        self.assertIn("runtime", injection_content)

        # 感知预览同样必须逐块对齐；多块场景由 test_prompt_pipeline 覆盖，
        # 这里校验 API 层的片段-正文一致性与未注入模块的空片段语义。
        injected_sources = [
            item for item in sense.json()["sources"] if item["injected_markdown"]
        ]
        self.assertGreaterEqual(len(injected_sources), 1)
        for item in injected_sources:
            self.assertTrue(
                item["injected_markdown"].startswith(f"[{item['id']}]\n"),
                item["id"],
            )
            self.assertIn(item["injected_markdown"], injection_content)
            self.assertEqual(
                item["injected_tokens"],
                estimate_text_tokens(item["injected_markdown"]),
            )
        for item in sense.json()["sources"]:
            if item["status"] != "active":
                self.assertEqual(item["injected_markdown"], "")

        refreshed = self.request(app, "POST", "/api/users/alice/sense/runtime/refresh")
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(refreshed.json()["updated"])
        self.assertEqual(
            refreshed.json()["source"]["collected_markdown"], "runtime refreshed"
        )

        runtime_dotenv = root / "sense" / "runtime" / ".env"
        runtime_dotenv.write_text("not-an-assignment\n", "utf-8")
        with patch("run.extensions.module_runtime.subprocess.Popen") as sense_process:
            invalid_environment = self.request(
                app,
                "POST",
                "/api/users/alice/sense/runtime/refresh",
            )
        self.assertEqual(invalid_environment.status_code, 500)
        self.assertIn("感知模块更新失败：runtime", invalid_environment.text)
        self.assertIn("模块 .env 无效", invalid_environment.text)
        sense_process.assert_not_called()
        runtime_dotenv.unlink()

        disabled_runtime = self.request(
            app,
            "PATCH",
            "/api/users/alice/sense/runtime/enabled",
            json={"enabled": False},
        )
        self.assertEqual(disabled_runtime.status_code, 200)
        self.assertEqual(disabled_runtime.json()["whitelist"], ["__kemo_none__"])
        self.assertEqual(
            self.request(app, "GET", "/api/users/alice/sense").json()["summary"][
                "enabled"
            ],
            0,
        )
        reenabled_runtime = self.request(
            app,
            "PATCH",
            "/api/users/alice/sense/runtime/enabled",
            json={"enabled": True},
        )
        self.assertEqual(reenabled_runtime.status_code, 200)

        enabled_network = self.request(
            app,
            "PATCH",
            "/api/users/alice/sense/network/enabled",
            json={"enabled": True},
        )
        self.assertEqual(enabled_network.status_code, 200)
        self.assertTrue(enabled_network.json()["enabled"])
        self.assertEqual(
            self.request(app, "GET", "/api/users/alice/sense").json()["summary"][
                "enabled"
            ],
            2,
        )
        disabled_network = self.request(
            app,
            "PATCH",
            "/api/users/alice/sense/network/enabled",
            json={"enabled": False},
        )
        self.assertEqual(disabled_network.status_code, 200)
        deleted_network = self.request(app, "DELETE", "/api/users/alice/sense/network")
        self.assertEqual(deleted_network.status_code, 200)
        self.assertTrue(deleted_network.json()["deleted"])
        self.assertFalse((root / "sense" / "network").exists())

        prompt = self.request(app, "GET", "/api/users/alice/prompt/sections")
        self.assertEqual(len(prompt.json()["sections"]), len(PROMPT_SECTION_ORDER))
        self.assertNotIn("safe memory preview", prompt.text)
        self.assertIn("expand", prompt.json())
        memory = self.request(app, "GET", "/api/users/alice/memory/summary")
        self.assertEqual(memory.json()["summary"]["seven_days"], 1)
        self.assertEqual(memory.json()["items"][0]["weight"], 2)
        self.assertEqual(memory.json()["items"][0]["filename"], "safe-memory.md")

        settings = self.request(app, "GET", "/api/users/alice/settings")
        self.assertEqual(settings.json()["provider"]["model"], "test-model")
        self.assertEqual(settings.json()["provider"]["reasoning_effort"], "medium")
        self.assertEqual(settings.json()["provider"]["timeout"], 45.0)
        self.assertEqual(settings.json()["schema_version"], 9)
        self.assertEqual(
            settings.json()["schema_versions"],
            {
                "config_schema": 1,
                "card_schema": CARD_SCHEMA_VERSION,
                "memory_storage_schema": 4,
            },
        )
        self.assertFalse(settings.json()["authentication"]["enabled"])
        self.assertTrue(settings.json()["features"]["expand_prompt_injection"])
        self.assertTrue(settings.json()["features"]["perception_prompt_injection"])
        self.assertEqual(
            settings.json()["source_policy"]["expand"]["injection_mode"],
            "dynamic",
        )
        self.assertEqual(
            settings.json()["source_policy"]["perception"]["injection_mode"],
            "dynamic",
        )
        self.assertNotIn("kemo_graph", settings.json()["source_policy"])
        self.assertNotIn("super-secret", settings.text)
        self.assertNotIn("api_key", settings.text)


if __name__ == "__main__":
    unittest.main()
