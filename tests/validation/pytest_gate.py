"""Per-case hang diagnostics and mandatory coverage of shipped Bridge contracts."""
from __future__ import annotations

import faulthandler
import sys

import pytest


def pytest_addoption(parser):
    parser.addoption("--require-bridge", action="store_true", help="Require the mobile and update contracts")


def required_groups(nodes):
    bridge = "expand/global/kemo_bridge/tests/"
    required = {item.split("::")[0] for item in nodes if item.startswith(bridge)}
    required.add(bridge + "test_mobile_api.py")
    required.add("tests/update_restart/test_update_modules.py::UpdateModuleTests::"
                 "test_builtin_expand_update_manifests_cover_runtime_and_panel_definitions")
    return required


def pytest_collection_finish(session):
    if not session.config.getoption("--require-bridge"):
        return
    nodes = {item.nodeid for item in session.items}
    required = required_groups(nodes)
    directory = session.config.rootpath / "expand/global/kemo_bridge/tests"
    required.update(p.relative_to(session.config.rootpath).as_posix() for p in directory.glob("test_*.py"))
    missing = required - nodes - {node.split("::")[0] for node in nodes}
    if missing:
        raise pytest.UsageError("Not collected: " + ", ".join(sorted(missing)))
    session.config.pluginmanager.register(BridgeEvidence(required))


class BridgeEvidence:
    def __init__(self, required):
        self.pending = required

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed:
            self.pending.discard(report.nodeid)
            self.pending.discard(report.nodeid.split("::")[0])

    def pytest_sessionfinish(self, session, exitstatus):
        if self.pending and not exitstatus and not session.config.option.collectonly:
            pytest.exit("Missing passing contracts: " + ", ".join(sorted(self.pending)), returncode=1)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item):
    if float(item.config.getini("faulthandler_timeout") or 0) > 0:
        # Pytest owns the process-wide watchdog when explicitly configured by the caller.
        yield
        return
    # CPython watchdog runs even with the GIL held; job/stage deadline remains the outer limit.
    budget = 600 if item.nodeid.startswith(("tests/cards/test_unlimited_run.py", "tests/persistence/")) else 300
    stream = sys.__stderr__ or sys.stderr
    faulthandler.dump_traceback_later(budget, file=stream, exit=True)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
