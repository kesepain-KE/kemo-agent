"""Shared, dependency-light runtime infrastructure."""

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from run.infra.runtime_diagnostics import (
        diagnostic_identifier as diagnostic_identifier,
        diagnostic_text as diagnostic_text,
    )

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from run.infra.cli_interactive import handle_interactive_command as handle_interactive_command
    from run.infra.cli import (
        handle_cli_request as handle_cli_request, handle_cli_compress as handle_cli_compress,
        handle_cli_status as handle_cli_status, resolve_interactive_context as resolve_interactive_context,
        stream_cli_request as stream_cli_request,
    )

from importlib import import_module as _import_module
from run.infra.read_cache import BoundedReadCache, cached_read_text, invalidate_source_cache

from . import storage_paths as storage_paths
from run.infra.atomic_io import replace_with_retry
from run.infra.sqlite_migrations import schema_migration, enable_wal, SchemaMigrationError
from run.infra.async_utils import run_awaitable
from run.infra.errors import ContextLengthExceededError, EngineError
from run.infra.file_search import FileSearchError, enumerate_search_paths, natural_path_key
from run.infra.lease import SystemCronLease
from run.infra.fulltext import compile_fulltext, load_simple, match_positions
from run.infra.log_retention import log_retention_from_config
from run.infra.process_identity import process_identity_matches, process_snapshot
from run.infra.session_writer import session_writer_lock
from run.infra.text_search import compile_query, match_span
from run.infra.usage import (
    merge_usage,
    merge_usage_dict,
    new_usage_total,
    record_provider_request,
    usage_from_dict,
)
from run.infra.process_utils import (
    cancellable_subprocess_kwargs,
    command_environment,
    detached_subprocess_kwargs,
    environment_delta,
    hidden_subprocess_kwargs,
    terminate_pid_tree,
    terminate_process_tree,
    visible_subprocess_kwargs,
)

__all__ = [
    "storage_paths",
    "SystemCronLease",
    "BoundedReadCache",
    "cached_read_text",
    "invalidate_source_cache",
    "ContextLengthExceededError",
    "EngineError",
    "FileSearchError",
    "compile_fulltext",
    "compile_query",
    "enumerate_search_paths",
    "load_simple",
    "log_retention_from_config",
    "match_positions",
    "match_span",
    "merge_usage",
    "merge_usage_dict",
    "natural_path_key",
    "new_usage_total",
    "process_identity_matches",
    "process_snapshot",
    "session_writer_lock",
    "record_provider_request",
    "usage_from_dict",
    "cancellable_subprocess_kwargs",
    "command_environment",
    "detached_subprocess_kwargs",
    "environment_delta",
    "handle_cli_request",
    "handle_interactive_command",
    "handle_cli_compress",
    "handle_cli_status",
    "hidden_subprocess_kwargs",
    "resolve_interactive_context",
    "schema_migration", "enable_wal", "SchemaMigrationError",
    "replace_with_retry",
    "run_awaitable",
    "stream_cli_request",
    "terminate_pid_tree",
    "terminate_process_tree",
    "visible_subprocess_kwargs",
]

_LAZY_MODULES = (
    "sqlite_migrations",
    "runtime_diagnostics",
    "log_store",
    "process_execution",
    "cli",
    "usage",
)


def __getattr__(name: str):
    if name == "handle_interactive_command":
        return _import_module("run.infra.cli_interactive").handle_interactive_command
    for module_name in _LAZY_MODULES:
        module = _import_module(f"run.infra.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
