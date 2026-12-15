import pytest

from run.conversation import CredentialInputError, GuidanceInput, check_conversation_text
from tests.cards import test_runtime
from tests.cards.test_runtime import history, response, run

root = test_runtime.root


def test_rejection_precedes_cardstream_and_provider_and_preserves_history(root):
    calls = []

    class Provider:
        def create(self, request):
            calls.append(request)
            return response(request)

    list(run(root, Provider(), text="普通文本 sk-learn"))
    before = [card.raw_payload_json for card in history(root)]
    secret = "sk-" + "synthetic" * 4
    events = list(run(root, Provider(), text=secret[:10], content=[{"type": "text", "text": secret[10:]}]))
    assert events[-1].type == "error" and secret not in str(events)
    assert len(calls) == 1 and [card.raw_payload_json for card in history(root)] == before
    with pytest.raises(CredentialInputError):
        GuidanceInput(text=secret)


@pytest.mark.parametrize("value", ["sk-learn", "token: 8192", "password: <your-password>",
                                   "-----BEGIN PRIVATE KEY----- 示例", "API_KEY: $" "{MY_LOCAL_KEY}"])
def test_examples_are_not_credentials(value):
    check_conversation_text(value)
