from types import SimpleNamespace

import pytest

from tests.validation import pytest_gate as gate


def test_skipped_bridge_contract_is_not_success():
    required = {"test_mobile.py"}
    evidence = gate.BridgeEvidence(required)
    session = SimpleNamespace(config=SimpleNamespace(option=SimpleNamespace(collectonly=False)))
    evidence.pytest_runtest_logreport(SimpleNamespace(when="call", passed=False, nodeid="test_mobile.py::t"))
    with pytest.raises(pytest.exit.Exception, match="Missing passing contracts"):
        evidence.pytest_sessionfinish(session, 0)
    evidence.pytest_runtest_logreport(SimpleNamespace(when="call", passed=True, nodeid="test_mobile.py::t"))
    evidence.pytest_sessionfinish(session, 0)


def test_collection_rejects_missing_update_contract(tmp_path):
    session = SimpleNamespace(config=SimpleNamespace(getoption=lambda _: True, rootpath=tmp_path),
                              items=[SimpleNamespace(nodeid="expand/global/kemo_bridge/tests/test_mobile_api.py::t")])
    with pytest.raises(pytest.UsageError, match="update_manifests"):
        gate.pytest_collection_finish(session)


@pytest.mark.parametrize("nodeid,timeout", [("tests/cards/test_unlimited_run.py::t", 600), ("tests/a.py::t", 300)])
def test_watchdog_always_disarmed(monkeypatch, nodeid, timeout):
    calls = []
    monkeypatch.setattr(gate.faulthandler, "dump_traceback_later", lambda delay, **kw: calls.append((delay, kw["exit"])))
    monkeypatch.setattr(gate.faulthandler, "cancel_dump_traceback_later", lambda: calls.append("cancel"))
    protocol = gate.pytest_runtest_protocol(SimpleNamespace(nodeid=nodeid, config=SimpleNamespace(getini=lambda _: 0)))
    next(protocol)
    protocol.close()
    assert calls == [(timeout, True), "cancel"]
