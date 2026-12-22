"""Real API, disposable users and deterministic local receipts; no live model calls."""
import json

import pytest

from run.cards import CardStore, IntegrationStore, session_key
from run.cards.usage import counts, identity, record
from run.history.session_api import withdraw_last_integration
from tests.web import test_web_backend
from web.app import create_app
from web.service import WebRunService


@pytest.fixture
def api(tmp_path):
    for user in ("alice", "bob"):
        directory = tmp_path / "users" / user
        (directory / "history").mkdir(parents=True)
        (directory / "user_config.yaml").write_text("{}", "utf8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/global_config.yaml").write_text("{}", "utf8")
    app = create_app(service=WebRunService(tmp_path))
    send = test_web_backend.WebBackendTests().request

    def http(url="runtime/tokens", method="GET", *, expected=200, **kwargs):
        path = url if url.startswith("/") else "/api/users/alice/" + url
        response = send(app, method, path, headers={"Origin": "http://localhost"}, **kwargs)
        assert response.status_code == expected, response.text[:500]
        return response.json()

    return http


def test_receipts_survive_unsubmitted_clear_close_withdraw_and_delete(tmp_path, api):
    store = CardStore(tmp_path, "alice")

    def check(expected):
        info = api("runtime/status?sections=tokens")["tokens"]
        assert sum(info["trend"]) == info["total_tokens"] == expected
        assert api()["tokens"] == info

    def turn(sid, n, inp, out, cache):
        iid = sid + str(n)
        run = IntegrationStore(store, "web", sid, iid)
        run.start()
        run.metered = True
        store.append("web", sid, iid, "user_text", {"text": "unit"}, level="initial", event_key=iid + ":initial")
        run.request_started()
        data = dict(input_tokens=inp, output_tokens=out, total_tokens=inp + out,
                    cached_input_tokens=cache, provider_request_count=1)
        with store.db(write=True) as db:
            record(db, run.usage_scope, identity("request", iid), "request", counts(data), model="test")
        if iid == "spaceA1":
            check(1100)
        run.update_usage(data)
        run.request_finished(accepted_seq=store.snapshot("web", sid).last_seq)
        run.finish("completed", final_payload={"text": "out"}, metadata={"usage": data})

    check(0)
    turn("spaceA", 1, 1000, 100, 800)
    turn("spaceA", 2, 500, 50, 100)
    check(1650)
    api("sessions/spaceA", "DELETE")
    check(1650)
    turn("spaceB", 1, 1000, 100, 800)
    turn("spaceB", 2, 500, 50, 100)
    check(3300)
    api("sessions/spaceB/close", "POST")
    check(3300)
    turn("spaceC", 1, 200, 20, 50)
    check(3520)
    page = api(params={"session": session_key("web", "spaceB"), "dimension": "turn", "page_size": 1})
    assert page["more"] and page["tokens"]["total_tokens"] == 1650
    assert page["rows"][0]["id"].startswith("spaceB")
    assert api("/api/users/bob/runtime/tokens")["tokens"]["total_tokens"] == 0
    withdraw_last_integration(tmp_path, "alice", "web", "spaceC", expected_integration_id="spaceC1",
                              expected_integration_count=1, expected_prompt="unit")
    check(3520)
    api("sessions/spaceB", "DELETE")
    api("sessions/spaceC", "DELETE")
    check(3520)
    for period in ("today", "7d", "30d", "year", "all"):
        details = api(params={"period": period})
        assert details["tokens"]["total_tokens"] == 3520
        assert details["tokens"]["request_count"] == 5
        assert details["tokens"]["cache_base"] == 3200
        assert details["rows"][0]["id"] == ""
        assert "space" not in json.dumps(details)


def test_only_global_retention_and_bounded_queries(tmp_path, api):
    def save(path, days, expected):
        api(path, "PATCH", expected=expected, json={"changes": {"cron": {"token_retention_days": days}}})

    assert api("/api/global-config")["config"]["cron"]["token_retention_days"] == 0
    save("/api/global-config", 730, 200)
    path = tmp_path / "config/global_config.yaml"
    before = path.read_bytes()
    for invalid in (-1, 3651, True, 1.5, "90"):
        save("/api/global-config", invalid, 400)
    save("config", 5, 400)
    assert path.read_bytes() == before and api()["retention_days"] == 730
    for params in ({"page": 0}, {"page_size": 101}, {"period": "wrong"}, {"dimension": "unknown"}):
        assert api(params=params, expected=400)["error"]["code"] == "invalid_request"
    assert not CardStore(tmp_path, "alice").path.exists()
