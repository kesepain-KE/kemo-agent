from __future__ import annotations

from typing import Any

from tests.type_assertions import require_present

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plugins.memory_manage import memory_ops
from plugins.memory_manage.memory_ops import (
    add_fragment,
    delete_fragment,
    edit_fragment,
    get_fragment,
    list_entries,
    search_by_content,
    search_many,
    search_by_title,
)
from plugins.memory_manage.tool import run as run_memory_manage
from run.memory import MemoryError as RuntimeMemoryError, MemoryStore
from run.tools import discover_tools, validate_arguments


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class MemoryManageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = {}
        (self.root / "config").mkdir()
        (self.root / "users" / "alice").mkdir(parents=True)
        (self.root / "users" / "bob").mkdir(parents=True)
        (self.root / "config" / "global_config.yaml").write_text("{}", "utf-8")
        for user in ("alice", "bob"):
            (self.root / "users" / user / "user_config.yaml").write_text(
                "{}",
                "utf-8",
            )

    def bind_profile(self) -> None:
        store = MemoryStore(self.root, "alice", self.config)
        store.create_fragment("seven_days", "画像依据", "用户偏好简洁回复。")
        store.set_important_view_sources(["画像依据.md"])

    def test_temporary_crud_keeps_index_in_sync(self) -> None:
        added = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "editor preference",
            "User prefers Vim.",
        )
        filename = added["filename"]
        store = MemoryStore(self.root, "alice", self.config)
        self.assertIsNotNone(store.get_entry("seven_days", filename))
        self.assertEqual(added["memory_ref"], f"seven_days:{filename}")
        self.assertEqual(
            search_by_title(self.root, "alice", self.config, "seven_days", "editor")[
                "matches"
            ][0]["filename"],
            filename,
        )
        self.assertIn(
            "Vim",
            search_by_content(self.root, "alice", self.config, "seven_days", "prefers")[
                "matches"
            ][0]["snippet"],
        )

        edited = edit_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            filename,
            "User prefers Neovim.",
            new_filename="terminal editor",
        )
        renamed = edited["new_filename"]
        self.assertIsNone(store.get_entry("seven_days", filename))
        self.assertIsNotNone(store.get_entry("seven_days", renamed))
        self.assertEqual(
            require_present(store.get_entry("seven_days", renamed))["content"],
            "User prefers Neovim.",
        )

        deleted = delete_fragment(
            self.root, "alice", self.config, "seven_days", renamed
        )
        self.assertTrue(deleted["deleted"])
        self.assertIsNone(store.get_entry("seven_days", renamed))

    def test_cross_tier_duplicate_names_are_rejected(self) -> None:
        store = MemoryStore(self.root, "alice", self.config)
        filename = "shared-device.md"
        store.create_fragment("seven_days", filename, "content from seven days")
        with self.assertRaises(FileExistsError):
            store.create_fragment("one_month", filename, "content from one month")
        renamed = edit_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            filename,
            "renamed content",
            new_filename="renamed-device.md",
        )["new_filename"]
        self.assertEqual(
            get_fragment(self.root, "alice", self.config, "seven_days", renamed)[
                "content"
            ],
            "renamed content",
        )
        deleted = delete_fragment(
            self.root, "alice", self.config, "seven_days", renamed
        )
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["memory_ref"], f"seven_days:{renamed}")
        self.assertTrue(deleted["row_removed"])
        self.assertFalse(deleted["index_removed"])
        self.assertFalse(deleted["file_removed"])
        self.assertFalse(deleted["repaired_orphan"])
        self.assertEqual(store.integrity_issues(), [])

    def test_permanent_and_important_documents_are_managed(self) -> None:
        permanent = add_fragment(
            self.root,
            "alice",
            self.config,
            "permanent",
            "stable identity",
            "The user is Alice.",
        )
        self.assertTrue(
            delete_fragment(
                self.root,
                "alice",
                self.config,
                "permanent",
                permanent["filename"],
            )["deleted"]
        )

        add_fragment(
            self.root,
            "alice",
            self.config,
            "important",
            "ignored",
            "# Hot profile\n\n- Alice",
        )
        self.bind_profile()
        important = get_fragment(
            self.root,
            "alice",
            self.config,
            "important",
            "memory_temporary_important.md",
        )
        self.assertIn("Hot profile", important["content"])
        self.assertIsNone(important["weight"])
        self.assertIsNone(important["expires_at"])
        edit_fragment(
            self.root,
            "alice",
            self.config,
            "important",
            "memory_temporary_important.md",
            "# Updated profile",
        )
        with self.assertRaisesRegex(RuntimeMemoryError, "不可删除"):
            delete_fragment(
                self.root,
                "alice",
                self.config,
                "important",
                "memory_temporary_important.md",
            )
        self.assertTrue(
            (self.root / "users" / "alice" / "memory_temporary_important.md").is_file()
        )

    def test_user_isolation_and_sensitive_content_rejection(self) -> None:
        add_fragment(
            self.root,
            "alice",
            self.config,
            "one_month",
            "private preference",
            "Alice likes concise replies.",
        )
        self.assertEqual(
            search_by_content(self.root, "bob", self.config, "one_month", "Alice")[
                "matches"
            ],
            [],
        )
        with self.assertRaisesRegex(ValueError, "敏感凭据"):
            add_fragment(
                self.root,
                "alice",
                self.config,
                "permanent",
                "secret",
                "api_key=abcd1234",
            )

    def test_self_improve_can_search_but_cannot_mutate_directly(self) -> None:
        context = {
            "root": str(self.root),
            "user": "alice",
            "agent": "self_improve",
            "agent_trigger": "context_compression",
        }
        self.assertEqual(
            run_memory_manage(
                "search_by_title",
                "seven_days",
                query="missing",
                context=context,
            )["matches"],
            [],
        )
        with self.assertRaises(PermissionError):
            run_memory_manage("list", "seven_days", context=context)
        with self.assertRaises(PermissionError):
            run_memory_manage(
                "get",
                "seven_days",
                filename="blocked.md",
                context=context,
            )
        with self.assertRaises(PermissionError):
            run_memory_manage(
                "add",
                "seven_days",
                filename="blocked",
                content="must be persisted by runtime",
                context=context,
            )

    def test_background_memory_work_cannot_read_important_but_user_review_can(
        self,
    ) -> None:
        important = self.root / "users" / "alice" / "memory_temporary_important.md"
        important.write_text("# 临时重要记忆\n\n- 用户偏好简洁回复。", "utf-8")

        self.bind_profile()
        for trigger in ("context_compression", "memory_promotion"):
            with self.subTest(trigger=trigger):
                with self.assertRaisesRegex(PermissionError, "禁止读取 important"):
                    run_memory_manage(
                        "search_by_content",
                        "important",
                        query="简洁",
                        context={
                            "root": str(self.root),
                            "user": "alice",
                            "agent": "self_improve",
                            "agent_trigger": trigger,
                        },
                    )

        manual = run_memory_manage(
            "search_by_content",
            "important",
            query="简洁",
            context={
                "root": str(self.root),
                "user": "alice",
                "agent": "self_improve",
                "agent_trigger": "manual_review",
            },
        )
        self.assertEqual(manual["total_matches"], 1)

        direct = run_memory_manage(
            "get",
            "important",
            filename="memory_temporary_important.md",
            context={"root": str(self.root), "user": "alice", "caller": "main_agent"},
        )
        self.assertIn("简洁回复", direct["content"])

    def test_direct_memory_reads_do_not_change_temporary_weight(self) -> None:
        added = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "只读记忆",
            "用户明确偏好只读查看。",
        )
        filename = added["filename"]
        context = {"root": str(self.root), "user": "alice", "caller": "main_agent", "memory_intent_current": True}

        get_fragment(self.root, "alice", self.config, "seven_days", filename)
        run_memory_manage(
            "search_by_content",
            "seven_days",
            query="只读查看",
            context=context,
        )

        metadata = MemoryStore(self.root, "alice", self.config).get_entry(
            "seven_days", filename
        )
        self.assertEqual(require_present(metadata)["weight"], 0)
        self.assertIsNone(require_present(metadata)["last_weight_date"])

    def test_manual_writes_enforce_fragment_granularity_and_important_is_read_only(self) -> None:
        context = {"root": str(self.root), "user": "alice", "caller": "main_agent", "memory_intent_current": True}
        oversized_fact = "字" * 4001
        with self.assertRaisesRegex(RuntimeMemoryError, "超过 4000 字"):
            run_memory_manage(
                "add",
                "seven_days",
                filename="oversized-fact",
                content=oversized_fact,
                context=context,
            )
        with self.assertRaisesRegex(RuntimeMemoryError, "B 类内容超过 4000 字"):
            run_memory_manage(
                "add",
                "seven_days",
                filename="oversized-b",
                content=oversized_fact,
                memory_type="B",
                context=context,
            )

        created = run_memory_manage(
            "add",
            "seven_days",
            filename="profile-cluster",
            content=oversized_fact[:3998],
            memory_type="A",
            context=context,
        )
        self.assertEqual(created["memory_type"], "A")
        edited = run_memory_manage(
            "edit",
            "seven_days",
            filename=created["filename"],
            content=oversized_fact[:3998] + "更新",
            memory_type="A",
            context=context,
        )
        self.assertEqual(edited["memory_type"], "A")

        for action in ("add", "edit", "delete"):
            with self.subTest(action=action):
                arguments = {
                    "filename": "memory_temporary_important.md",
                    "context": context,
                }
                if action != "delete":
                    arguments["content"] = "禁止直接写入"
                with self.assertRaisesRegex(PermissionError, "只读热画像"):
                    run_memory_manage(action, "important", **arguments)

    def test_manual_writes_accept_doubled_limits_and_preserve_content_on_overflow(self) -> None:
        context = {"root": str(self.root), "user": "alice", "caller": "main_agent", "memory_intent_current": True}
        for memory_type, limit in (("A", 4000), ("B", 4000)):
            with self.subTest(memory_type=memory_type):
                created = run_memory_manage(
                    "add", "seven_days", filename=f"boundary-{memory_type}",
                    content="甲" * limit, memory_type=memory_type, context=context,
                )
                filename = created["filename"]
                self.assertEqual(
                    get_fragment(self.root, "alice", self.config, "seven_days", filename)["content"],
                    "甲" * limit,
                )
                run_memory_manage(
                    "edit", "seven_days", filename=filename, content="乙" * limit,
                    memory_type=memory_type, context=context,
                )
                for action in ("add", "edit"):
                    with self.subTest(action=action), self.assertRaisesRegex(
                        RuntimeMemoryError, f"{memory_type} 类内容超过 {limit} 字"
                    ):
                        run_memory_manage(
                            action, "seven_days",
                            filename=filename if action == "edit" else f"overflow-{memory_type}",
                            content="丙" * (limit + 1), memory_type=memory_type, context=context,
                        )
                self.assertEqual(
                    get_fragment(self.root, "alice", self.config, "seven_days", filename)["content"],
                    "乙" * limit,
                )

    def test_important_memory_agent_can_read_but_cannot_mutate_directly(self) -> None:
        add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "source",
            "stable source",
        )
        context = {
            "root": str(self.root),
            "user": "alice",
            "agent": "memory_temporary_important",
            "agent_trigger": "periodic_scan",
        }
        listed = run_memory_manage(
            "list",
            "seven_days",
            compact=True,
            include_content=True,
            context=context,
        )
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["entries"][0]["content"], "stable source")
        with self.assertRaises(PermissionError):
            run_memory_manage(
                "delete",
                "seven_days",
                filename="source.md",
                context=context,
            )
        with self.assertRaises(PermissionError):
            run_memory_manage(
                "add",
                "seven_days",
                filename="blocked",
                content="must be persisted by runtime",
                context=context,
            )

    def test_list_and_get_return_bounded_metadata_and_exact_content(self) -> None:
        filenames = []
        for index in range(4):
            filenames.append(
                add_fragment(
                    self.root,
                    "alice",
                    self.config,
                    "half_year",
                    f"device {index}",
                    f"Device {index} details",
                )["filename"]
            )
        listed = list_entries(self.root, "alice", self.config, "half_year", limit=3)
        self.assertEqual(listed["total"], 4)
        self.assertEqual(len(listed["entries"]), 3)
        self.assertTrue(listed["truncated"])
        self.assertNotIn("content", listed["entries"][0])
        self.assertEqual(
            listed["entries"][0]["memory_ref"],
            f"half_year:{listed['entries'][0]['filename']}",
        )
        self.assertIsInstance(listed["entries"][0]["weight"], int)
        self.assertIsNotNone(listed["entries"][0]["expires_at"])

        fetched = get_fragment(
            self.root, "alice", self.config, "half_year", filenames[0]
        )
        self.assertEqual(fetched["content"], "Device 0 details")
        self.assertEqual(fetched["filename"], filenames[0])
        self.assertIsInstance(fetched["weight"], int)
        routed = run_memory_manage(
            "get",
            "half_year",
            filename=filenames[0],
            context={"root": str(self.root), "user": "alice"},
        )
        self.assertEqual(routed["content"], "Device 0 details")

        permanent = add_fragment(
            self.root,
            "alice",
            self.config,
            "permanent",
            "stable profile",
            "Permanent body",
        )
        permanent_list = list_entries(self.root, "alice", self.config, "permanent")
        self.assertIsNone(permanent_list["entries"][0]["weight"])
        self.assertIsNone(permanent_list["entries"][0]["expires_at"])
        compact_permanent = list_entries(
            self.root,
            "alice",
            self.config,
            "permanent",
            compact=True,
        )
        self.assertEqual(
            set(compact_permanent["entries"][0]),
            {"memory_ref", "filename", "weight", "id", "revision"},
        )
        permanent_get = get_fragment(
            self.root,
            "alice",
            self.config,
            "permanent",
            permanent["filename"],
        )
        self.assertIsNone(permanent_get["weight"])
        self.assertEqual(permanent_get["content"], "Permanent body")

    def test_list_supports_compact_pagination_without_losing_entries(self) -> None:
        filenames = [
            add_fragment(
                self.root,
                "alice",
                self.config,
                "seven_days",
                f"paged memory {index}",
                f"Paged memory body {index}",
            )["filename"]
            for index in range(5)
        ]

        first = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=2,
            offset=0,
            compact=True,
        )
        self.assertEqual(first["total"], 5)
        self.assertEqual(first["offset"], 0)
        self.assertEqual(first["next_offset"], 2)
        self.assertTrue(first["has_more"])
        self.assertTrue(first["truncated"])
        self.assertTrue(first["compact"])
        self.assertEqual(
            set(first["entries"][0]),
            {"memory_ref", "filename", "weight", "id", "revision"},
        )
        self.assertFalse(first["include_content"])

        second = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=2,
            offset=first["next_offset"],
            compact=True,
        )
        self.assertEqual(second["offset"], 2)
        self.assertEqual(second["next_offset"], 4)
        self.assertTrue(second["has_more"])

        final = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=2,
            offset=second["next_offset"],
            compact=True,
        )
        self.assertEqual(final["offset"], 4)
        self.assertIsNone(final["next_offset"])
        self.assertFalse(final["has_more"])
        self.assertFalse(final["truncated"])
        self.assertEqual(
            [
                entry["filename"]
                for page in (first, second, final)
                for entry in page["entries"]
            ],
            filenames,
        )

        detailed = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=1,
        )
        self.assertFalse(detailed["compact"])
        for field in (
            "created_at",
            "content_updated_at",
            "last_used_at",
            "expires_at",
        ):
            self.assertIn(field, detailed["entries"][0])

        with_content = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=2,
            compact=True,
            include_content=True,
        )
        self.assertTrue(with_content["include_content"])
        self.assertEqual(
            [entry["content"] for entry in with_content["entries"]],
            ["Paged memory body 0", "Paged memory body 1"],
        )

        permanent = add_fragment(
            self.root,
            "alice",
            self.config,
            "permanent",
            "batch permanent",
            "Permanent batch body",
        )
        permanent_page = list_entries(
            self.root,
            "alice",
            self.config,
            "permanent",
            compact=True,
            include_content=True,
        )
        self.assertEqual(
            permanent_page["entries"][0]["filename"], permanent["filename"]
        )
        self.assertEqual(
            permanent_page["entries"][0]["content"], "Permanent batch body"
        )

        add_fragment(
            self.root,
            "alice",
            self.config,
            "important",
            "ignored",
            "# 临时重要记忆\n\n- Batch view body",
        )
        self.bind_profile()
        important_page = list_entries(
            self.root,
            "alice",
            self.config,
            "important",
            compact=True,
            include_content=True,
        )
        self.assertIn("Batch view body", important_page["entries"][0]["content"])

        with self.assertRaisesRegex(ValueError, "include_content 必须是布尔值"):
            invalid_options: dict[str, Any] = {"include_content": 1}
            list_entries(
                self.root,
                "alice",
                self.config,
                "seven_days",
                **invalid_options,
            )

    def test_list_all_paginates_four_tiers_and_excludes_important(self) -> None:
        expected = []
        for tier in ("seven_days", "one_month", "half_year", "permanent"):
            for index in range(2):
                added = add_fragment(
                    self.root, "alice", self.config, tier,
                    f"{tier}-{index}", f"body-{tier}-{index}",
                )
                expected.append((tier, added["filename"]))
        important = self.root / "users" / "alice" / "memory_temporary_important.md"
        important.write_text("HOT VIEW", "utf-8")
        entries = []
        offset = 0
        for page_size in (3, 3, 2):
            page = run_memory_manage(
                "list", "all", limit=3, offset=offset, compact=True, include_content=True,
                context={"root": str(self.root), "user": "alice"},
            )
            self.assertEqual(page["tier"], "all")
            self.assertEqual(page["total"], 8)
            self.assertEqual(len(page["entries"]), page_size)
            entries.extend(page["entries"])
            offset += page_size
            self.assertEqual(page["has_more"], offset < 8)
            self.assertEqual(page["next_offset"], offset if offset < 8 else None)
        self.assertEqual([(item["tier"], item["filename"]) for item in entries], expected)
        for item in entries:
            self.assertEqual(item["memory_ref"], f"{item['tier']}:{item['filename']}")
            self.assertEqual(item["content"], f"body-{item['tier']}-{Path(item['filename']).stem.rsplit('-', 1)[1]}")
            self.assertEqual(item["weight"], None if item["tier"] == "permanent" else 0)
            self.assertNotIn("expires_at", item)
        detailed = list_entries(self.root, "alice", self.config, "all", limit=1)
        self.assertIn("expires_at", detailed["entries"][0])
        self.assertNotIn("content", detailed["entries"][0])
        self.assertEqual(list_entries(self.root, "bob", self.config, "all")["total"], 0)

    def test_list_all_character_budget_continues_across_tier_boundaries(self) -> None:
        tiers = ("seven_days", "one_month", "half_year", "permanent")
        for tier in tiers:
            add_fragment(self.root, "alice", self.config, tier, tier, "x" * 700)
        for offset, tier in enumerate(tiers):
            page = list_entries(
                self.root, "alice", self.config, "all", limit=500, offset=offset,
                compact=True, include_content=True, page_char_limit=1000,
            )
            self.assertEqual(page["total"], 4)
            self.assertEqual(len(page["entries"]), 1)
            self.assertEqual(page["entries"][0]["tier"], tier)
            self.assertEqual(page["entries"][0]["content"], "x" * 700)
            self.assertEqual(page["has_more"], offset < 3)
            self.assertEqual(page["next_offset"], offset + 1 if offset < 3 else None)
            self.assertEqual(page["page_limited_by_chars"], offset < 3)

    def test_list_content_pages_are_bounded_by_serialized_character_budget(
        self,
    ) -> None:
        for index in range(4):
            add_fragment(
                self.root,
                "alice",
                self.config,
                "seven_days",
                f"large page {index}",
                f"entry-{index}-" + ("x" * 700),
            )

        first = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=500,
            compact=True,
            include_content=True,
            page_char_limit=1_000,
        )
        self.assertEqual(len(first["entries"]), 1)
        self.assertEqual(first["next_offset"], 1)
        self.assertTrue(first["has_more"])
        self.assertTrue(first["page_limited_by_chars"])
        self.assertEqual(first["page_char_limit"], 1_000)

        second = list_entries(
            self.root,
            "alice",
            self.config,
            "seven_days",
            limit=500,
            offset=first["next_offset"],
            compact=True,
            include_content=True,
            page_char_limit=1_000,
        )
        self.assertEqual(second["entries"][0]["filename"], "large page 1.md")

        with self.assertRaisesRegex(ValueError, "page_char_limit 必须是整数"):
            list_entries(
                self.root,
                "alice",
                self.config,
                "seven_days",
                page_char_limit=True,
            )

    def test_single_and_batch_search_share_snippet_budget(self) -> None:
        args = (self.root, "alice", self.config, "seven_days")
        body = "前" * 3200 + "needle" + "后" * 3200
        # A legacy oversized row may be read, but a new write must not create it.
        from run.memory.store import connection
        add_fragment(*args, "long-document", "needle")
        with connection(self.root, "alice", write=True) as db:
            db.execute("UPDATE memory_fragments SET content=? WHERE filename='long-document.md'", (body,))
        for size, expected in ((240, 240), (6000, 6000), (6001, 6000)):
            with self.subTest(size=size):
                single = search_by_content(*args, "needle", context_chars=size)
                batch = search_many(*args, [{"content": "needle"}], context_chars=size)
                snippet = single["matches"][0]["snippet"]
                self.assertEqual(snippet, batch["results"][0]["matches"][0]["snippet"])
                self.assertEqual(len(snippet), expected)
                self.assertIn("needle", snippet)

    def test_search_is_bounded_case_aware_and_never_returns_full_content(self) -> None:
        long_body = "prefix " * 80 + "RaspberryPi" + " suffix" * 80
        for index in range(5):
            add_fragment(
                self.root,
                "alice",
                self.config,
                "one_month",
                f"Device Profile {index}",
                long_body,
            )

        content_result = search_by_content(
            self.root,
            "alice",
            self.config,
            "one_month",
            "raspberrypi",
            limit=3,
            context_chars=80,
        )
        self.assertEqual(content_result["total_matches"], 5)
        self.assertEqual(len(content_result["matches"]), 3)
        self.assertTrue(content_result["truncated"])
        for match in content_result["matches"]:
            self.assertNotIn("content", match)
            self.assertEqual(match["memory_ref"], f"one_month:{match['filename']}")
            self.assertLessEqual(len(match["snippet"]), 80)
            self.assertIn("RaspberryPi", match["snippet"])
            self.assertTrue(match["snippet"].startswith("…"))
            self.assertTrue(match["snippet"].endswith("…"))

        self.assertEqual(
            search_by_content(
                self.root,
                "alice",
                self.config,
                "one_month",
                "raspberrypi",
                case_sensitive=True,
            )["total_matches"],
            0,
        )
        title_result = search_by_title(
            self.root,
            "alice",
            self.config,
            "one_month",
            "device profile",
            limit=2,
        )
        self.assertEqual(title_result["total_matches"], 5)
        self.assertEqual(len(title_result["matches"]), 2)
        self.assertTrue(title_result["truncated"])
        self.assertEqual(
            search_by_title(
                self.root,
                "alice",
                self.config,
                "one_month",
                "device profile",
                case_sensitive=True,
            )["total_matches"],
            0,
        )
        with self.assertRaisesRegex(ValueError, "list action"):
            search_by_content(self.root, "alice", self.config, "one_month", "")
        with self.assertRaisesRegex(ValueError, "list action"):
            search_by_title(self.root, "alice", self.config, "one_month", "")

    def test_search_many_matches_a_batch_across_memory_tiers(self) -> None:
        add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "回答偏好",
            "用户偏好简洁回答。",
        )
        add_fragment(
            self.root,
            "alice",
            self.config,
            "permanent",
            "设备信息",
            "用户的主力设备是工作站。",
        )

        with patch(
            "plugins.memory_manage.memory_ops._tier_entries",
            wraps=memory_ops._tier_entries,
        ) as tier_entries:
            result = search_many(
                self.root,
                "alice",
                self.config,
                "all",
                [
                    {"title": "回答偏好", "content": "简洁回答"},
                    {"title": "设备", "content": "主力设备"},
                ],
                include_content=True,
            )
        self.assertEqual(tier_entries.call_count, 4)

        self.assertEqual(len(result["results"]), 2)
        self.assertTrue(result["include_content"])
        self.assertEqual(
            result["results"][0]["matches"][0]["memory_ref"],
            "seven_days:回答偏好.md",
        )
        self.assertEqual(
            result["results"][0]["matches"][0]["matched_by"],
            ["title", "content"],
        )
        self.assertTrue(result["results"][0]["matches"][0]["matched_terms"])
        self.assertGreater(result["results"][0]["matches"][0]["match_score"], 0)
        self.assertEqual(
            result["results"][1]["matches"][0]["memory_ref"],
            "permanent:设备信息.md",
        )
        self.assertEqual(
            result["results"][1]["matches"][0]["content"],
            "用户的主力设备是工作站。",
        )

    def test_long_keyword_query_matches_related_memory_without_common_term_noise(
        self,
    ) -> None:
        related = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "Git 提交风格偏好",
            "用户要求 Git 提交说明必须独特，并且不使用表情符号。",
        )["filename"]
        unrelated = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "项目提交时间",
            "项目需要提交测试报告并确认更新时间。",
        )["filename"]

        result = search_by_content(
            self.root,
            "alice",
            self.config,
            "all",
            "Git 提交 独特更新说明 无表情包",
        )

        filenames = [item["filename"] for item in result["matches"]]
        self.assertIn(related, filenames)
        self.assertNotIn(unrelated, filenames)
        match = next(item for item in result["matches"] if item["filename"] == related)
        self.assertFalse(match["exact_match"])
        self.assertGreaterEqual(match["match_coverage"], 0.5)
        self.assertIn("提交", match["matched_terms"])

        persisted = MemoryStore(self.root, "alice", self.config).upsert_candidates(
            [
                {
                    "filename": match["filename"],
                    "content": "用户要求 Git 提交说明必须独特，并且不使用表情符号。",
                }
            ]
        )
        self.assertEqual(persisted["created"], [])
        self.assertEqual(persisted["updated"], [related])
        self.assertEqual(
            require_present(MemoryStore(self.root, "alice", self.config).get_entry(
                "seven_days", related
            ))["weight"],
            0,
        )

    def test_title_search_ranks_exact_before_fuzzy_and_rejects_one_bigram(self) -> None:
        exact = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "Git 提交风格",
            "exact",
        )["filename"]
        fuzzy = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "Git 提交偏好与说明风格",
            "fuzzy",
        )["filename"]
        unrelated = add_fragment(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "项目提交排期",
            "unrelated",
        )["filename"]

        result = search_by_title(
            self.root,
            "alice",
            self.config,
            "seven_days",
            "Git 提交风格",
        )

        self.assertEqual(result["matches"][0]["filename"], exact)
        self.assertTrue(result["matches"][0]["exact_match"])
        self.assertIn(fuzzy, [item["filename"] for item in result["matches"]])
        self.assertNotIn(unrelated, [item["filename"] for item in result["matches"]])

    def test_single_search_actions_accept_all_memory_fragment_tiers(self) -> None:
        for tier, title in (
            ("seven_days", "STM32 临时记录"),
            ("one_month", "STM32 月度记录"),
            ("half_year", "STM32 半年记录"),
            ("permanent", "STM32 永久记录"),
        ):
            add_fragment(
                self.root,
                "alice",
                self.config,
                tier,
                title,
                f"{title}：使用 STM32 控制器。",
            )

        content_result = run_memory_manage(
            "search_by_content",
            "all",
            query="stm32",
            limit=20,
            context={"root": str(self.root), "user": "alice"},
        )
        self.assertEqual(content_result["tier"], "all")
        self.assertEqual(content_result["total_matches"], 4)
        self.assertFalse(content_result["truncated"])
        self.assertEqual(
            {match["tier"] for match in content_result["matches"]},
            {"seven_days", "one_month", "half_year", "permanent"},
        )
        self.assertTrue(
            all(
                match["memory_ref"].startswith(f"{match['tier']}:")
                for match in content_result["matches"]
            )
        )

        title_result = search_by_title(
            self.root,
            "alice",
            self.config,
            "all",
            "STM32",
            limit=2,
        )
        self.assertEqual(title_result["total_matches"], 4)
        self.assertEqual(len(title_result["matches"]), 2)
        self.assertTrue(title_result["truncated"])
        listed = list_entries(self.root, "alice", self.config, "all")
        self.assertEqual(listed["total"], 4)
        self.assertEqual({entry["tier"] for entry in listed["entries"]},
                         {"seven_days", "one_month", "half_year", "permanent"})

    def test_history_match_modes_work_for_single_and_batch_searches(self) -> None:
        add_fragment(self.root, "alice", self.config, "permanent", "Vim", "Vim")
        add_fragment(self.root, "alice", self.config, "one_month", "Neovim", "Neovim")
        add_fragment(self.root, "alice", self.config, "seven_days", "Vim editor", "Vim editor")
        context = {"root": str(self.root), "user": "alice"}
        for mode, query, regex, sensitive, expected in (
            ("substring", "vim", False, False, {"Vim.md", "Neovim.md", "Vim editor.md"}),
            ("word", "vim", False, False, {"Vim.md", "Vim editor.md"}),
            ("exact", "vim", False, False, {"Vim.md"}),
            ("exact", "vim", False, True, set()),
            ("substring", r"^(?:Neo)?vim$", True, False, {"Vim.md", "Neovim.md"}),
            ("substring", r"^vim$", True, True, set()),
        ):
            for action in ("search_by_title", "search_by_content", "search_many"):
                with self.subTest(mode=mode, regex=regex, sensitive=sensitive, action=action):
                    params: dict[str, Any] = ({"queries": [{"title": query, "content": query}]}
                              if action == "search_many" else {"query": query})
                    result = run_memory_manage(
                        action, "all", **params, match_mode=mode, regex=regex,
                        case_sensitive=sensitive, context=context,
                    )
                    matches = (result["results"][0]["matches"] if action == "search_many"
                               else result["matches"])
                    self.assertEqual({item["filename"] for item in matches}, expected)
                    for item in matches:
                        self.assertNotIn("content", item)
                        self.assertTrue(item["memory_ref"].endswith(item["filename"]))

    def test_search_rejects_invalid_modes_and_regular_expressions(self) -> None:
        for action in ("search_by_title", "search_by_content", "search_many"):
            for options, error in (
                ({"match_mode": "fuzzy"}, "match_mode"),
                ({"regex": "true"}, "regex"),
                ({"regex": True}, "正则"),
            ):
                with self.subTest(action=action, options=options):
                    params: dict[str, Any] = ({"queries": [{"title": "["}]}
                              if action == "search_many" else {"query": "["})
                    invalid_params: dict[str, Any] = {**params, **options}
                    with self.assertRaisesRegex(ValueError, error):
                        run_memory_manage(
                            action, "all", **invalid_params,
                            context={"root": str(self.root), "user": "alice"},
                        )

    def test_manifest_exposes_batch_search_and_bounded_parameters(self) -> None:
        tool = discover_tools(PROJECT_ROOT, "kesepain").get("memory_manage")
        self.assertEqual(tool.version, "1.12.0")
        schema = tool.input_schema
        change = schema["properties"]["changes"]["items"]["properties"]
        self.assertEqual(set(change["op"]["enum"]), {
            "repair", "merge", "archive", "compact", "split", "classify", "link", "unlink",
        })
        self.assertIn("new_filename", change)
        self.assertNotIn("content", change)
        self.assertEqual(
            set(schema["properties"]["action"]["enum"]),
            {
                "list",
                "get",
                "search_by_title",
                "search_by_content",
                "search_many", "query", "neighbors",
                "sources",
                "add",
                "edit",
                "delete",
                "forget",
                "maintain",
            },
        )
        for field in (
            "queries",
            "changes",
            "memory_ref",
            "archive_id",
            "limit",
            "offset",
            "compact",
            "include_content",
            "page_char_limit",
            "context_chars",
            "case_sensitive",
            "match_mode",
            "regex",
            "memory_type",
        ):
            self.assertIn(field, schema["properties"])
        validate_arguments(schema, {"action": "sources", "memory_ref": "seven_days:示例.md"})
        validate_arguments(
            schema,
            {
                "action": "list",
                "tier": "seven_days",
                "limit": 100,
                "offset": 200,
                "compact": True,
                "include_content": True,
                "page_char_limit": 80000,
            },
        )
        validate_arguments(
            schema,
            {
                "action": "search_by_content",
                "tier": "half_year",
                "query": "树莓派",
                "limit": 3,
                "context_chars": 6000,
                "case_sensitive": False,
            },
        )
        validate_arguments(
            schema,
            {
                "action": "search_many",
                "tier": "all",
                "queries": [{"title": "树莓派", "content": "主机配置"}],
            },
        )


if __name__ == "__main__":
    unittest.main()
