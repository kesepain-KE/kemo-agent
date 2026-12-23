from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from run.config import build_prompt_bundle, refresh_memory_prompt_bundle
from run.memory import MemoryStore, connection


class ImportantMemoryLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "users/alice").mkdir(parents=True)
        (self.root / "users/bob").mkdir(parents=True)
        self.now = datetime.now(timezone.utc)
        self.store = MemoryStore(self.root, "alice", {})
        self.store.create_fragment("seven_days", "source.md", "original fact", now=self.now)
        self.store.set_important_view_sources(["source.md"], now=self.now)
        self.path = self.root / "users/alice/memory_temporary_important.md"
        self.path.write_text("DERIVED_PROFILE", "utf-8")

    def test_valid_and_legacy_status_are_distinct_and_reads_do_not_weight(self) -> None:
        before = self.store.get_entry("seven_days", "source.md")
        self.assertEqual(self.store.important_view_status()["status"], "valid")
        self.assertTrue(self.store.important_view_is_current())
        self.assertEqual(self.store.load_important_view_sources(), {"source.md"})
        self.assertEqual(self.store.get_entry("seven_days", "source.md"), before)
        other = MemoryStore(self.root, "bob", {})
        self.assertEqual(other.important_view_status()["status"], "untracked")
        self.assertFalse(other.important_view_is_current())

    def test_changed_source_keeps_warning_without_restoring_strict_validity(self) -> None:
        config = {"memory": {
            "prompt_injection": True,
            "tiered_prompt_injection": True,
            "important_prompt_injection": True,
        }}
        original = build_prompt_bundle(self.root, "alice", config, plugin_manifests=())
        self.assertIn("DERIVED_PROFILE", original.text)
        self.store.edit_fragment("seven_days", "source.md", "updated fact", now=self.now)
        status = self.store.important_view_status()
        self.assertEqual(status["reason_codes"], ["source_changed"])
        self.assertFalse(self.store.important_view_is_current())
        self.assertEqual(self.store.load_important_view_sources(), set())
        for bundle in (
            build_prompt_bundle(self.root, "alice", config, plugin_manifests=()),
            refresh_memory_prompt_bundle(original, self.root, "alice", config, memory_store=self.store),
        ):
            self.assertIn("DERIVED_PROFILE", bundle.text)
            self.assertIn("部分记忆依据已过期或发生变化", bundle.text)
            self.assertIn("updated fact", bundle.text)
            self.assertIn("memory_temporary_important.md", bundle.memory_files)
        self.assertEqual(self.path.read_text("utf-8"), "DERIVED_PROFILE")
        self.store.set_important_view_sources(["source.md"])
        self.assertEqual(self.store.important_view_status()["status"], "valid")
        self.assertIn("DERIVED_PROFILE", build_prompt_bundle(self.root, "alice", config, plugin_manifests=()).text)

    def test_expired_important_only_memory_has_warning_including_runtime_refresh(self) -> None:
        config = {"memory": {
            "prompt_injection": True,
            "tiered_prompt_injection": False,
            "important_prompt_injection": True,
        }}
        original = build_prompt_bundle(self.root, "alice", config, plugin_manifests=())
        self.assertIn("DERIVED_PROFILE", original.text)
        self.assertNotIn("original fact", original.text)
        with patch("run.memory.utc_now", return_value=self.now + timedelta(days=8)):
            for bundle in (
                build_prompt_bundle(self.root, "alice", config, plugin_manifests=()),
                refresh_memory_prompt_bundle(original, self.root, "alice", config, memory_store=self.store),
            ):
                self.assertIn("DERIVED_PROFILE", bundle.text)
                self.assertIn("以最新信息为准", bundle.text)
                self.assertEqual(bundle.memory_files, ("memory_temporary_important.md",))
        self.assertEqual(self.path.read_text("utf-8"), "DERIVED_PROFILE")

    def test_deleted_and_promoted_sources_have_honest_short_reasons(self) -> None:
        self.store.delete_fragment("seven_days", "source.md")
        status = self.store.important_view_status()
        self.assertEqual(status["reason_codes"], ["source_missing"])
        self.assertIn("已删除或清理", status["reason"])
        self.assertNotIn("DERIVED_PROFILE", build_prompt_bundle(self.root, "alice", {}, plugin_manifests=()).text)
        self.store.create_fragment("seven_days", "new.md", "fact", now=self.now)
        self.store.set_important_view_sources(["new.md"])
        self.store._promote_location(self.store.locate("new.md"), "permanent", self.now)
        self.assertTrue(self.store.important_view_status()["is_current"])
        self.assertNotIn("注意甄别", build_prompt_bundle(self.root, "alice", {}, plugin_manifests=()).text)
        self.store.config["memory"] = {"portrait_sources": ["seven_days"]}
        self.assertEqual(self.store.important_view_status()["reason_codes"], ["source_revoked"])
        self.assertFalse(self.store.important_view(enabled=True, budget=24000)[2])

    def test_archive_is_distinguished_from_unexplained_loss_until_rebuild(self) -> None:
        before = self.store.prompt_revision()
        future = self.now + timedelta(days=8)
        with patch("run.memory.utc_now", return_value=future):
            self.assertNotEqual(before, self.store.prompt_revision())
        self.store.create_fragment("one_month", "other.md", "other fact")
        self.store.set_important_view_sources(["source.md", "other.md"])
        self.assertEqual(self.store.review_due(now=future)["deleted"], ["source.md"])
        status, _, candidate = self.store.important_view(enabled=True, budget=20000)
        self.assertEqual(status["reason_codes"], ["source_archived"])
        self.assertIn("DERIVED_PROFILE", candidate)
        self.store.forget("other.md")
        status, _, candidate = self.store.important_view(enabled=True, budget=20000)
        self.assertIn("source_missing", status["reason_codes"])
        self.assertEqual(candidate, "")
        self.store.set_important_view_sources([])
        self.assertEqual(self.store.important_view_status()["status"], "valid")

    def test_explicit_revision_blocks_profile_even_after_archive(self) -> None:
        from hashlib import sha256
        self.store.upsert_candidates([{
            "expected_content_hash": sha256(b"original fact").hexdigest(),
            "action": "revise", "memory_ref": "seven_days:source.md", "content": "corrected fact",
        }])
        self.assertIn("source_corrected", self.store.important_view_status()["reason_codes"])
        self.assertFalse(self.store.important_view(enabled=True, budget=20000)[2])
        self.store.review_due(now=self.now + timedelta(days=9))
        self.assertFalse(self.store.important_view(enabled=True, budget=20000)[2])

    def test_warning_obeys_both_switches_and_shares_the_character_limit(self) -> None:
        def prompt(**memory):
            return build_prompt_bundle(self.root, "alice", {"memory": {
                "tiered_prompt_injection": False, **memory,
            }}, plugin_manifests=())

        self.assertNotIn("注意甄别", prompt().text)
        self.store.edit_fragment("seven_days", "source.md", "new fact")
        for options in ({"prompt_injection": False}, {"important_prompt_injection": False},
                        {"important_memory_max_chars": 0}, {"important_memory_max_chars": 4}):
            self.assertNotIn("DERIVED_PROFILE", prompt(**options).text)
            self.assertNotIn("注意甄别", prompt(**options).text)
        section = next(x for x in prompt(important_memory_max_chars=55).sections if x.name == "important_memory")
        self.assertEqual(len(section.content), 55)
        self.assertTrue(section.truncated)
        self.assertIn("注意甄别", section.content)
        self.assertEqual(self.path.read_text("utf-8"), "DERIVED_PROFILE")
        self.path.write_bytes(b"\xff")
        self.assertNotIn("memory_temporary_important.md", prompt().memory_files)

    def test_expiry_is_checked_before_cleanup_and_never_deletes_old_content(self) -> None:
        expired_now = self.now + timedelta(days=8)
        with patch("run.memory.utc_now", return_value=expired_now):
            self.assertEqual(self.store.important_view_status()["reason_codes"], ["source_expired"])
            self.assertFalse(self.store.important_view_is_current())
            self.assertEqual(self.store.load_important_view_sources(), set())
            self.assertIn("注意甄别", build_prompt_bundle(self.root, "alice", {}, plugin_manifests=()).text)
        self.assertIsNotNone(self.store.get_entry("seven_days", "source.md"))
        self.assertEqual(self.path.read_text("utf-8"), "DERIVED_PROFILE")

    def test_corrupt_provenance_count_fails_closed_without_exposing_sources(self) -> None:
        with connection(self.root, "alice", write=True) as database:
            database.execute("UPDATE memory_meta SET value='bad' WHERE key='important_view_count'")
        status = self.store.important_view_status()
        self.assertEqual(status["reason_codes"], ["invalid_metadata"])
        self.assertFalse(status["is_current"])
        self.assertFalse(self.store.important_view(enabled=True, budget=20000)[2])
        self.assertNotIn("source.md", str(status))
        self.assertNotIn("original fact", str(status))
