"""Known SQLite locations. Enumerating fixed slots never opens a database."""
from pathlib import Path
import re

SUBAGENT_ID = re.compile(r"agent-task-[a-f0-9]{32}")
PRIVATE_STORES = "runtime/subagent_stores"
LOG_DATABASE = "runtime/logs.sqlite3"
USER_DATABASES = {
    "history": "history/cards.sqlite3",
    "memory": "improve/memory.sqlite3",
    "agents": "runtime/agent_tasks.sqlite3",
    "plans": "task_plan/task_plans.sqlite3",
    "usage": "runtime/token_usage.sqlite3",
}
UPDATE_ONLY = {"legacy_history": "cards.sqlite3", "media_cache": "runtime/media_assets.sqlite3"}


def diagnostic_databases(root: Path, directory: Path) -> dict[str, Path]:
    return {**{key: directory / name for key, name in USER_DATABASES.items()}, "logs": root / LOG_DATABASE}
