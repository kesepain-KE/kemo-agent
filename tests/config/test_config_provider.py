from __future__ import annotations

from provider.protocol.models import KemoResponse

from tests.type_assertions import require_type

from tests.type_assertions import require_present

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from provider.factory import create_provider
from provider.protocol.enums import MessageRole, ResponseStatus, StreamEventType
from provider.protocol.models import (
    KemoRequest,
    MessageItem,
    ModelCapabilities,
    ReasoningConfig,
    ToolCallItem,
    text_from_content,
)
from provider.schema import ProviderAuthError, ProviderError
from run.config import (
    ConfigError,
    DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS,
    cron_session_idle_close_seconds,
    load_config,
    load_kemo_yaml,
    provider_runtime_config,
    resolve_capability_model,
)
from run.cards import CardStore
from run.extensions.model_capabilities import (
    clear_model_capability_cache,
    declared_input_token_limit,
    resolve_reasoning_selection,
)


class MockChatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests: list[dict] = []

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        type(self).requests.append(
            {
                "path": self.path,
                "body": body,
                "authorization": self.headers.get("Authorization"),
            }
        )
        if self.headers.get("Authorization") == "Bearer bad-key":
            self._json(
                401,
                {
                    "error": {
                        "message": "invalid key",
                        "type": "auth_error",
                        "code": 401,
                    }
                },
            )
            return
        if body.get("model") == "broken-model":
            self._json(
                502,
                {
                    "detail": {
                        "error": {
                            "message": "upstream failed",
                            "type": "provider_error",
                        }
                    }
                },
            )
            return
        if body.get("stream"):
            if body.get("model") == "tool-stream":
                lines = [
                    {
                        "id": "stream-tool",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call-1",
                                            "function": {
                                                "name": "history_search",
                                                "arguments": '{"query":"hel',
                                            },
                                        }
                                    ]
                                }
                            }
                        ],
                    },
                    {
                        "id": "stream-tool",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call-1",
                                            "function": {
                                                "name": "history_search",
                                                "arguments": 'lo","limit":2}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                    {
                        "id": "stream-tool",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 5,
                            "completion_tokens": 3,
                            "total_tokens": 8,
                        },
                    },
                ]
            elif body.get("model") == "truncated-tool-stream":
                lines = [
                    {
                        "id": "stream-truncated-tool",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call-truncated",
                                            "function": {
                                                "name": "history_search",
                                                "arguments": '{"query":"unfinished',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "length",
                            }
                        ],
                    }
                ]
            elif body.get("model") == "eof-with-finish":
                lines = [
                    {
                        "id": "stream-eof",
                        "choices": [
                            {
                                "delta": {"content": "complete"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ]
            else:
                lines = [
                    {"id": "stream-1", "choices": [{"delta": {"content": "你"}}]},
                    {"id": "stream-1", "choices": [{"delta": {"content": "好"}}]},
                    {
                        "id": "stream-1",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 4,
                            "completion_tokens": 2,
                            "total_tokens": 6,
                        },
                    },
                ]
            payload = "".join(
                f"data: {json.dumps(line, ensure_ascii=False)}\n\n" for line in lines
            )
            if body.get("model") != "eof-with-finish":
                payload += "data: [DONE]\n\n"
            raw = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if body.get("model") == "truncated-tool":
            self._json(
                200,
                {
                    "id": "chat-truncated-tool",
                    "model": body.get("model"),
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call-truncated",
                                        "type": "function",
                                        "function": {
                                            "name": "history_search",
                                            "arguments": '{"query":"unfinished',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "length",
                        }
                    ],
                },
            )
            return
        response = {
            "id": "chat-1",
            "model": body.get("model"),
            "choices": [
                {"message": {"content": "mock reply"}, "finish_reason": "stop"}
            ],
        }
        if body.get("model") != "no-usage":
            response["usage"] = {
                "prompt_tokens": 3,
                "completion_tokens": 2,
                "total_tokens": 5,
            }
        self._json(200, response)

    def _json(self, status: int, value: object) -> None:
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ServerMixin:
    server: ThreadingHTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        MockChatHandler.requests = []
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockChatHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)


class ConfigAndHistoryTests(unittest.TestCase):
    def test_active_context_soft_limit_defaults_to_384k_with_user_overrides(self) -> None:
        self.assertEqual(DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS, 384_000)
        _, root = self.make_root()
        global_path = root / "config/global_config.yaml"
        global_config = json.loads(global_path.read_text("utf-8"))
        global_config["agents"] = {"max_active_context_tokens": 2500}
        global_path.write_text(json.dumps(global_config), "utf-8")
        self.assertEqual(load_config("bob", root)["agents"]["max_active_context_tokens"], 2500)
        user_path = root / "users/bob/user_config.yaml"
        user_path.write_text(json.dumps({"agents": {"max_active_context_tokens": 0}}), "utf-8")
        self.assertEqual(load_config("bob", root)["agents"]["max_active_context_tokens"], 0)

    def test_session_idle_close_threshold_is_global_and_bounded(self) -> None:
        self.assertEqual(cron_session_idle_close_seconds({}), 5400)
        self.assertEqual(
            cron_session_idle_close_seconds({"cron": {"session_idle_close_seconds": 7200}}),
            7200,
        )
        with self.assertRaises(ConfigError):
            cron_session_idle_close_seconds({"cron": {"session_idle_close_seconds": 3599}})
        with self.assertRaises(ConfigError):
            cron_session_idle_close_seconds({"cron": {"session_idle_close_seconds": "bad"}})

    def make_root(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "config").mkdir()
        (root / "users" / "alice" / "history").mkdir(parents=True)
        (root / "users" / "bob" / "history").mkdir(parents=True)
        (root / "config" / "global_config.yaml").write_text(
            json.dumps(
                {
                    "provider": {"type": "kemo", "model": "global-model"},
                    "nested": {"a": 1, "b": 2},
                    "task_plan": {"max_steps": 20, "auto_retry_on_fix": False},
                }
            ),
            "utf-8",
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "provider": {"type": "chat", "model": "user-model"},
                    "nested": {"b": 9},
                    "task_plan": {"auto_retry_on_fix": True},
                }
            ),
            "utf-8",
        )
        (root / "users" / "bob" / "user_config.yaml").write_text("{}", "utf-8")
        return temporary, root

    def test_deep_user_override(self) -> None:
        _, root = self.make_root()
        config = load_config("alice", root)
        self.assertEqual(
            config["provider"],
            {"type": "chat", "model": "user-model"},
        )
        self.assertEqual(config["nested"], {"a": 1, "b": 9})
        self.assertEqual(
            config["task_plan"],
            {"max_steps": 20, "auto_retry_on_fix": True},
        )

        default_config = load_config("bob", root)
        self.assertFalse(default_config["task_plan"]["auto_retry_on_fix"])

    def test_memory_category_switches_are_user_owned_with_enabled_defaults(self) -> None:
        _, root = self.make_root()
        global_path = root / "config/global_config.yaml"
        global_config = json.loads(global_path.read_text("utf-8"))
        global_config["memory"] = {
            "prompt_injection": True,
            "tiered_prompt_injection": False,
            "temporary_prompt_injection": False,
            "permanent_prompt_injection": False,
            "important_prompt_injection": False,
        }
        global_path.write_text(json.dumps(global_config), "utf-8")
        self.assertTrue(load_config("bob", root)["memory"]["tiered_prompt_injection"])
        self.assertTrue(load_config("bob", root)["memory"]["important_prompt_injection"])
        user_path = root / "users/alice/user_config.yaml"
        user_config = json.loads(user_path.read_text("utf-8"))
        for field in ("tiered_prompt_injection", "temporary_prompt_injection", "permanent_prompt_injection",
                      "important_prompt_injection"):
            for invalid in ("false", 0, [], {}):
                with self.subTest(field=field, invalid=invalid):
                    user_config["memory"] = {field: invalid}
                    user_path.write_text(json.dumps(user_config), "utf-8")
                    with self.assertRaisesRegex(ConfigError, field):
                        load_config("alice", root)

    def test_global_provider_is_not_a_user_fallback(self) -> None:
        _, root = self.make_root()
        config = load_config("bob", root)
        self.assertNotIn("provider", config)
        with self.assertRaises(ConfigError):
            provider_runtime_config(config)

    def test_kemo_yaml_is_loaded_without_overriding_process_environment(self) -> None:
        _, root = self.make_root()
        (root / "kemo.yaml").write_text(
            "# comment\nTEST_DOTENV_VALUE: from-file\nTEST_DOTENV_KEEP: from-file\n",
            "utf-8",
        )
        with patch.dict(os.environ, {"TEST_DOTENV_KEEP": "from-process"}, clear=False):
            load_config("alice", root)
            self.assertEqual(os.environ["TEST_DOTENV_VALUE"], "from-file")
            self.assertEqual(os.environ["TEST_DOTENV_KEEP"], "from-process")
        os.environ.pop("TEST_DOTENV_VALUE", None)

    def test_kemo_yaml_rejects_duplicate_variables(self) -> None:
        _, root = self.make_root()
        path = root / "kemo.yaml"
        path.write_text(
            "TEST_DUPLICATE_VALUE: first\nTEST_DUPLICATE_VALUE: last\n",
            "utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                load_kemo_yaml(path)
            self.assertNotIn("TEST_DUPLICATE_VALUE", os.environ)

    def test_kemo_yaml_stringifies_scalars_and_can_override_environment(self) -> None:
        _, root = self.make_root()
        path = root / "kemo.yaml"
        path.write_text(
            'TEST_KEMO_QUOTED: "on"\n'
            "TEST_KEMO_INTEGER: 1357\n"
            "TEST_KEMO_BOOLEAN: false\n"
            "TEST_KEMO_EMPTY:\n"
            "TEST_KEMO_EXISTING: from-file\n",
            "utf-8",
        )
        with patch.dict(os.environ, {"TEST_KEMO_EXISTING": "from-process"}, clear=False):
            load_kemo_yaml(path)
            self.assertEqual(os.environ["TEST_KEMO_QUOTED"], "on")
            self.assertEqual(os.environ["TEST_KEMO_INTEGER"], "1357")
            self.assertEqual(os.environ["TEST_KEMO_BOOLEAN"], "false")
            self.assertEqual(os.environ["TEST_KEMO_EMPTY"], "")
            self.assertEqual(os.environ["TEST_KEMO_EXISTING"], "from-process")
            load_kemo_yaml(path, override=True)
            self.assertEqual(os.environ["TEST_KEMO_EXISTING"], "from-file")
        for name in (
            "TEST_KEMO_QUOTED",
            "TEST_KEMO_INTEGER",
            "TEST_KEMO_BOOLEAN",
            "TEST_KEMO_EMPTY",
        ):
            os.environ.pop(name, None)

    def test_kemo_yaml_rejects_invalid_values_before_mutating_environment(self) -> None:
        _, root = self.make_root()
        path = root / "kemo.yaml"
        path.write_text(
            "TEST_KEMO_ATOMIC: from-file\n"
            "TEST_KEMO_INVALID:\n"
            "  nested: value\n",
            "utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                load_kemo_yaml(path)
            self.assertNotIn("TEST_KEMO_ATOMIC", os.environ)

    def test_root_dotenv_is_not_loaded(self) -> None:
        _, root = self.make_root()
        (root / ".env").write_text("TEST_LEGACY_ROOT_DOTENV=legacy\n", "utf-8")
        with patch.dict(os.environ, {}, clear=True):
            load_config("alice", root)
            self.assertNotIn("TEST_LEGACY_ROOT_DOTENV", os.environ)

    def test_runtime_secret_from_environment(self) -> None:
        config = {
            "provider": {"type": "chat", "model": "test", "api_key_env": "OPENAI_API_KEY"}
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "runtime-secret"}, clear=False):
            provider = provider_runtime_config(config)
        self.assertEqual(provider["api_key"], "runtime-secret")
        self.assertEqual(provider["base_url"], "https://api.openai.com/v1")
        self.assertTrue(provider["stream"])
        self.assertEqual(provider["timeout"], 120.0)

    def test_reasoning_effort_is_normalized_and_cannot_be_disabled(self) -> None:
        for configured, expected in (
            ("minimal", "minimal"),
            ("high", "high"),
            ("max", "max"),
            ("none", "medium"),
            ("xhigh", "medium"),
            ("invalid", "medium"),
            (None, "medium"),
        ):
            provider = provider_runtime_config(
                {
                    "provider": {
                        "type": "chat",
                        "model": "test",
                        "api_key": "key",
                        "reasoning_effort": configured,
                    }
                }
            )
            self.assertEqual(provider["reasoning_effort"], expected)

    def test_kemo_runtime_preserves_gateway_declared_logical_effort(self) -> None:
        for effort in ("xhigh", "ultra"):
            with self.subTest(effort=effort):
                provider = provider_runtime_config(
                    {
                        "provider": {
                            "type": "kemo",
                            "model": "test",
                            "api_key": "key",
                            "reasoning_effort": effort,
                        }
                    }
                )
                self.assertEqual(provider["reasoning_effort"], effort)

    def test_kemo_runtime_never_preserves_none_effort(self) -> None:
        provider = provider_runtime_config(
            {
                "provider": {
                    "type": "kemo",
                    "model": "test",
                    "api_key": "key",
                    "reasoning_effort": "none",
                }
            }
        )
        self.assertEqual(provider["reasoning_effort"], "medium")

    def test_only_chat_and_kemo_provider_types_are_accepted(self) -> None:
        with self.assertRaisesRegex(ConfigError, "chat.*kemo"):
            provider_runtime_config(
                {"provider": {"type": "openai", "model": "test", "api_key": "key"}}
            )

    def test_inline_api_key_and_multimodal_model_precedence(self) -> None:
        config = {
            "provider": {
                "type": "kemo",
                "model": "chat-model",
                "api_key": "inline-key",
                "api_key_env": "OPENAI_API_KEY",
            },
            "multimodal_models": {
                "vision": "vision-model",
                "image_generation": "",
                "file_understanding": "document-model",
            },
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "environment-key"}, clear=False):
            provider = provider_runtime_config(config)
        self.assertEqual(provider["api_key"], "inline-key")
        self.assertEqual(resolve_capability_model(config, "vision"), "vision-model")
        self.assertEqual(resolve_capability_model(config, "file_understanding"), "document-model")
        self.assertEqual(
            resolve_capability_model(config, "image_generation"),
            "chat-model",
        )

    def test_provider_base_url_environment_fallback_and_explicit_precedence(
        self,
    ) -> None:
        env = {
            "KEMO_BASE_URL": "https://kemo-env.test/gateway/",
            "OPENAI_BASE_URL": "https://openai-env.test/v1/",
        }
        with patch.dict(os.environ, env, clear=False):
            policy = {"provider_security": {"allowed_hosts": ["kemo-env.test", "openai-env.test", "explicit.test"]}}
            kemo = provider_runtime_config(
                {**policy, "provider": {"type": "kemo", "model": "test", "api_key": "key"}}
            )
            chat = provider_runtime_config(
                {**policy, "provider": {"type": "chat", "model": "test", "api_key": "key"}}
            )
            explicit = provider_runtime_config(
                {
                    **policy,
                    "provider": {
                        "type": "kemo",
                        "base_url": "https://explicit.test/v1/",
                        "model": "test",
                        "api_key": "key",
                    }
                }
            )
        self.assertEqual(kemo["base_url"], "https://kemo-env.test/gateway")
        self.assertEqual(chat["base_url"], "https://openai-env.test/v1")
        self.assertEqual(explicit["base_url"], "https://explicit.test/v1")

    def test_history_isolates_users_sources_and_sessions(self) -> None:
        _, root = self.make_root()
        alice, bob = CardStore(root, "alice"), CardStore(root, "bob")
        for store, source in ((alice, "cli"), (alice, "qq"), (bob, "cli")):
            store.ensure_session(source, "default")
        alice.append("cli", "default", "fixture", "user_text", {"text": "private"})
        self.assertNotEqual(alice.path, bob.path)
        self.assertEqual(alice.raw_page("cli", "default")[0].raw_payload["text"], "private")
        self.assertEqual(alice.raw_page("qq", "default"), ())
        self.assertEqual(bob.raw_page("cli", "default"), ())

    def test_sqlite_card_append_updates_event_and_counter_in_one_transaction(self) -> None:
        _, root = self.make_root()
        store = CardStore(root, "alice")
        store.ensure_session("cli", "complete")
        card = store.append("cli", "complete", "fixture", "user_text", {"text": "complete"})
        snapshot = store.snapshot("cli", "complete")
        self.assertEqual(snapshot.cards, (card,))
        self.assertEqual(snapshot.last_seq, 1)
        self.assertEqual(snapshot.history_tokens, card.view_tokens)
        self.assertTrue(store.path.is_file())


class ProviderTests(ServerMixin, unittest.TestCase):
    def config(
        self, mode: str, model: str = "mock-model", key: str = "test-key"
    ) -> dict:
        return {
            "type": mode,
            "base_url": self.base_url,
            "api_key": key,
            "model": model,
            "timeout": 5,
        }

    @staticmethod
    def request(model: str = "mock-model", *, stream: bool = False) -> KemoRequest:
        return KemoRequest(
            protocol_version="2.0",
            request_id="req_test_request",
            model=model,
            stream=stream,
            system_prompt="",
            input=[MessageItem.text(MessageRole.USER, "hello")],
        )

    def test_chat_bridge_request_and_exact_usage(self) -> None:
        provider = create_provider(self.config("chat"))
        response = provider.create(self.request())
        message = next(
            item for item in require_type(response, KemoResponse).output if isinstance(item, MessageItem)
        )
        self.assertEqual(text_from_content(message.content), "mock reply")
        self.assertTrue(response.usage.measurement.exact)
        self.assertEqual(response.usage.total_tokens, 5)
        request = MockChatHandler.requests[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["authorization"], "Bearer test-key")

    def test_chat_bridge_reasoning_declaration_has_effective_wire_mapping(self) -> None:
        config = self.config("chat")
        config["capabilities"] = {"reasoning": {"supported": True,
            "efforts": ["minimal", "low", "medium", "high", "max"],
            "returns": ["none", "content", "auto"]},
            "transport": {"reasoning": {"request_format": "effort"}}}
        chat = create_provider(config)
        request = self.request().model_copy(
            update={
                "reasoning": ReasoningConfig.model_validate({
                    "enabled": True,
                    "effort": "high",
                    "return_mode": "content",
                    "context": "auto",
                }),
            }
        )
        response = chat.create(request)
        self.assertEqual(require_type(response, KemoResponse).status, ResponseStatus.COMPLETED)
        sent = MockChatHandler.requests[-1]["body"]
        self.assertEqual(sent["reasoning_effort"], "high")
        self.assertNotIn("reasoning_enabled", sent)
        self.assertTrue(chat.capabilities(request.model).reasoning.supported)
        self.assertEqual(
            chat.capabilities(request.model).reasoning.efforts,
            ["minimal", "low", "medium", "high", "max", "xhigh", "ultra"],
        )
        chat_selection = resolve_reasoning_selection(
            {},
            {
                "type": "chat",
                "model": request.model,
                "reasoning_effort": "high",
            },
            chat,
        )
        self.assertTrue(chat_selection.enabled)
        self.assertEqual(chat_selection.effort, "high")
        self.assertEqual(chat_selection.status, "enabled")

        class KemoCapabilities:
            def capabilities(self, model: str) -> ModelCapabilities:
                return ModelCapabilities.model_validate({
                           'protocol_version': "2.0",
                           'model': model,
                           'provider_id': "kemo",
                           'provider_model': model,
                           'reasoning': {
                        "supported": True,
                        "efforts": ["medium", "high"],
                        "summary": True,
                        "returns": ["none", "summary", "auto"],
                    },
                       })

        runtime = {
            "type": "kemo",
            "base_url": "https://gateway.test/v1",
            "api_key": "test-key",
            "model": "reasoning-model",
            "reasoning_effort": "high",
        }
        clear_model_capability_cache(runtime)
        selection = resolve_reasoning_selection(
            {},
            runtime,
            KemoCapabilities(),
        )
        self.assertTrue(selection.enabled)
        self.assertEqual(selection.effort, "high")
        self.assertEqual(selection.status, "enabled")

    def test_declared_input_token_limit_accepts_typed_and_legacy_locations(self) -> None:
        typed = ModelCapabilities.model_validate({
                    'protocol_version': "2.0",
                    'model': "typed",
                    'provider_id': "mock",
                    'provider_model': "typed",
                    'limits': {"context_window": 200_000, "max_input_tokens": 150_000},
                })
        self.assertEqual(declared_input_token_limit(typed), 150_000)

        legacy = ModelCapabilities(
            protocol_version="2.0",
            model="legacy",
            provider_id="mock",
            provider_model="legacy",
            extensions={
                "limits": {
                    "context_window": 300_000,
                    "max_input_tokens": 120_000,
                }
            },
        )
        self.assertEqual(declared_input_token_limit(legacy), 120_000)
        typed.limits.context_window = 100_000
        self.assertEqual(declared_input_token_limit(typed), 150_000)
        legacy.limits.context_window = 80_000
        self.assertEqual(declared_input_token_limit(legacy), 120_000)
        legacy.extensions["limits"].pop("max_input_tokens")
        self.assertEqual(declared_input_token_limit(legacy), 80_000)
        self.assertIsNone(declared_input_token_limit(None))

    def test_chat_missing_usage_is_marked_estimated(self) -> None:
        provider = create_provider(self.config("chat", model="no-usage"))
        response = provider.create(self.request("no-usage"))
        self.assertFalse(response.usage.measurement.exact)
        self.assertGreater(response.usage.total_tokens or 0, 0)

    def test_stream_parsing_and_usage(self) -> None:
        provider = create_provider(self.config("chat"))
        events = list(provider.stream(self.request(stream=True)))
        self.assertEqual(
            "".join(
                event.delta or ""
                for event in events
                if event.type == StreamEventType.OUTPUT_TEXT_DELTA
            ),
            "你好",
        )
        usage = [
            event.usage
            for event in events
            if event.type == StreamEventType.USAGE_UPDATED
        ][-1]
        self.assertIsNotNone(usage)
        self.assertEqual(require_present(usage).total_tokens, 6)
        self.assertEqual(events[-1].type, StreamEventType.RESPONSE_COMPLETED)

    def test_stream_tool_arguments_are_joined(self) -> None:
        provider = create_provider(self.config("chat", model="tool-stream"))
        events = list(provider.stream(self.request("tool-stream", stream=True)))
        calls = [
            event.item
            for event in events
            if event.type == StreamEventType.TOOL_CALL_COMPLETED
        ]
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], ToolCallItem)
        self.assertTrue(require_type(require_present(calls[0]), ToolCallItem).call_id.startswith("callid_"))
        self.assertEqual(require_type(require_present(calls[0]), ToolCallItem).name, "history_search")
        self.assertEqual(require_type(require_present(calls[0]), ToolCallItem).arguments, {"query": "hello", "limit": 2})
        self.assertEqual(require_type(require_present(calls[0]), ToolCallItem).arguments_raw, '{"query":"hello","limit":2}')
        self.assertEqual(events[-1].type, StreamEventType.RESPONSE_COMPLETED)

    def test_truncated_chat_tool_arguments_are_never_published(self) -> None:
        provider = create_provider(self.config("chat", model="truncated-tool"))
        response = provider.create(self.request("truncated-tool"))
        self.assertEqual(require_type(response, KemoResponse).status, ResponseStatus.INCOMPLETE)
        self.assertEqual(require_present(require_type(response, KemoResponse).incomplete_details)["reason"], "output_truncated")
        response_details = json.dumps(
            require_present(require_type(response, KemoResponse).incomplete_details).model_dump(mode="json"),
            ensure_ascii=False,
        )
        self.assertNotIn("arguments_raw", response_details)
        self.assertNotIn('{"query":"unfinished', response_details)
        self.assertFalse(
            any(isinstance(item, ToolCallItem) for item in require_type(response, KemoResponse).output)
        )

        stream_provider = create_provider(
            self.config("chat", model="truncated-tool-stream")
        )
        events = list(
            stream_provider.stream(
                self.request("truncated-tool-stream", stream=True)
            )
        )
        self.assertFalse(
            any(
                event.type == StreamEventType.TOOL_CALL_COMPLETED
                for event in events
            )
        )
        self.assertEqual(events[-1].type, StreamEventType.RESPONSE_INCOMPLETE)
        stream_details = json.dumps(
            require_present(require_present(events[-1].response).incomplete_details).model_dump(mode="json"),
            ensure_ascii=False,
        )
        self.assertNotIn("arguments_raw", stream_details)
        self.assertNotIn('{"query":"unfinished', stream_details)
        self.assertTrue(
            require_present(require_present(events[-1].response).incomplete_details).details["invalid_tool_calls"][0][
                "arguments_diagnostic"
            ]["content_omitted"]
        )

    def test_clean_eof_after_finish_reason_is_accepted(self) -> None:
        provider = create_provider(self.config("chat", model="eof-with-finish"))
        events = list(provider.stream(self.request("eof-with-finish", stream=True)))
        self.assertEqual(events[-1].type, StreamEventType.RESPONSE_COMPLETED)
        self.assertEqual(require_present(events[-1].response).status, ResponseStatus.COMPLETED)

    def test_auth_error_mapping(self) -> None:
        provider = create_provider(self.config("chat", key="bad-key"))
        with self.assertRaises(ProviderAuthError) as caught:
            provider.create(self.request())
        self.assertEqual(caught.exception.status_code, 401)

    def test_gateway_error_body_is_preserved(self) -> None:
        provider = create_provider(self.config("chat", model="broken-model"))
        with self.assertRaises(ProviderError) as caught:
            provider.create(self.request("broken-model"))
        self.assertIn("upstream failed", str(caught.exception))
        self.assertIsNotNone(caught.exception.body)

    def test_kemo_mode_has_no_chat_surface(self) -> None:
        provider = create_provider(
            {
                "type": "kemo",
                "base_url": "http://127.0.0.1:8741",
                "api_key": "test-key",
                "model": "group:chat-default",
            }
        )
        self.assertEqual(provider.mode, "kemo")
        self.assertFalse(hasattr(provider, "chat"))
        self.assertFalse(hasattr(provider, "chat_stream"))


if __name__ == "__main__":
    unittest.main()
