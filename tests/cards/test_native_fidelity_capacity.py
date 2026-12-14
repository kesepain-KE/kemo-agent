import pytest

from run.cards import CardStore, prepare_request
from run.cards.errors import CardCapacityError


def test_native_fidelity_capacity_fail_does_not_change_raw_or_view(tmp_path):
    (tmp_path / "users/alice/history").mkdir(parents=True)
    store = CardStore(tmp_path, "alice")
    store.ensure_session("web", "fidelity-budget")
    store.append("web", "fidelity-budget", "run_preview", "user_text", {"text": "keep " * 800}, level="initial")
    view = store.snapshot("web", "fidelity-budget")
    raw = store.raw_page("web", "fidelity-budget")

    def no_summary(_):
        raise AssertionError("native preview must fail before starting an ordinary summary")

    with pytest.raises(CardCapacityError, match="native_compaction_required"):
        prepare_request(store, "web", "fidelity-budget", system_prompt="", dynamic_tail=lambda: {},
                        tools=[], input_limit=100, summarize=no_summary, allow_compaction=False)
    assert store.snapshot("web", "fidelity-budget") == view
    assert store.raw_page("web", "fidelity-budget") == raw
