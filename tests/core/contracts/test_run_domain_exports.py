"""Domain facade contracts, including cold imports without prior pytest module caches."""
from importlib import import_module
from pathlib import Path
import subprocess
import sys

import pytest


EXPORTS = {
    "modules": {
        "spec": ("ModuleKind", "ModuleSpec"),
        "paths": ("module_path",),
        "collect": ("collect",),
    },
    "retry": {
        "loop": ("RetryLedger", "RunAttemptContext", "run_attempts"),
        "policy": ("MAX_ATTEMPTS", "FailureView", "HOST_CONTROL_EXCEPTIONS", "backoff_seconds",
                   "mark_retry_exhausted", "raise_if_host_exception", "retry_reason", "should_retry",
                   "should_retry_new_run", "view_from_error", "view_from_event", "view_from_exception"),
        "recovery": ("MAX_RECOVERY_CALLS", "MAX_RECOVERY_CHARS"),
        "tool_dedup": ("attempt_dedup_policy",),
    },
    "infra": {
        "file_search": ("natural_path_key",),
        "usage": ("new_usage_total", "record_provider_request", "usage_from_dict"),
    },
}


@pytest.mark.parametrize("domain", EXPORTS)
def test_domain_reexports_original_objects(domain):
    package = import_module(f"run.{domain}")
    for implementation, names in EXPORTS[domain].items():
        module = import_module(f"run.{domain}.{implementation}")
        for name in names:
            assert name in package.__all__
            assert getattr(package, name) is getattr(module, name)


def test_existing_public_names_are_preserved():
    from run import config, conversation, infra
    from run.history import session_payload
    from run.modules import collect

    assert callable(collect) and callable(session_payload)
    assert config.natural_path_key is infra.natural_path_key
    for name in EXPORTS["infra"]["usage"]:
        assert getattr(conversation, name) is getattr(infra, name)


def test_natural_path_key_keeps_existing_order_and_normalization():
    from run.config import natural_path_key as key

    assert key("file2") < key("file10")
    assert key(Path("Dir", "FiLe2")) == key("dir/file2") == key(r"DIR\file02")


ORDER = tuple(EXPORTS)


@pytest.mark.parametrize("order", [(), *((name,) for name in ORDER), ORDER, ORDER[::-1]])
def test_domain_imports_start_cold(order):
    statements = ["import run, sys", "assert not any(m.startswith('run.') for m in sys.modules)"]
    for domain in order:
        symbols = [name for group in EXPORTS[domain].values() for name in group]
        statements.append(f"from run.{domain} import " + ", ".join(symbols))
        statements.append("assert not {'run.engine', 'run.config.prompt_sources', "
                          "'run.config.prompt_source_helpers', 'run.conversation.runtime'} & sys.modules.keys()")
    result = subprocess.run(
        [sys.executable, "-B", "-c", "\n".join(statements)],
        cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
