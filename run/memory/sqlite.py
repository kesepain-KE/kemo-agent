"""SQLite-backed implementation of the tiered memory engine.

The public store remains a single entry point while cohesive fragment,
promotion, candidate/weight, and important-view behaviors live in mixins.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from run.memory.sqlite_support import _store_lock
import run.memory.rules as rules
from run.memory.store import database_path
from run.memory.sqlite_fragments import FragmentStoreMixin
from run.memory.sqlite_promotion import PromotionStoreMixin
from run.memory.sqlite_candidates import CandidateStoreMixin
from run.memory.sqlite_important import ImportantStoreMixin


class SqliteMemoryStore(
    FragmentStoreMixin,
    PromotionStoreMixin,
    CandidateStoreMixin,
    ImportantStoreMixin,
):
    def __init__(self, root: Path, user: str, config: dict[str, Any]) -> None:
        self.root = root.resolve()
        self.user = user
        self.config = config
        rules.memory_domain_rules(config)
        self.rules = rules.tier_rules(config)
        self._lock = _store_lock(self.root, user)

    def database_path(self) -> Path:
        return database_path(self.root, self.user)

    def prompt_revision(self):
        """Content revisions, not access/weight writes or Provider polling."""
        from run.memory.clock import current_time, iso
        from run.memory.store import connection
        revision = (0, 0, "", 0, "", 0, None, None)
        if self.database_path().is_file():
            with connection(self.root, self.user) as db:
                revision = tuple(db.execute(
                    "SELECT count(*),coalesce(sum(revision),0),coalesce(max(content_updated_at),''),"
                    "(SELECT count(*) FROM memory_fact_replacements),"
                    "(SELECT coalesce(max(confirmed_at),'') FROM memory_fact_replacements),"
                    "(SELECT count(*) FROM memory_fragments f "
                    "WHERE f.expires_at<=?),"
                    "(SELECT value FROM memory_meta WHERE key='important_view_revision'),"
                    "(SELECT value FROM memory_meta WHERE key='control_anchor') "
                    "FROM memory_fragments", (iso(current_time()),)).fetchone())
        important = self.root / "users" / self.user / "memory_temporary_important.md"
        try:
            stat = important.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        return revision, stamp
