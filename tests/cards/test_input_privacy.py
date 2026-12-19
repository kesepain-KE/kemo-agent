import json

import pytest
from provider.protocol.models import MessageItem, text_from_content

from run.conversation import CredentialInputError, GuidanceInput, check_conversation_text
from tests.cards import test_runtime
from tests.cards.test_runtime import call, definition, history, response, run

root = test_runtime.root


def test_runtime_accepts_already_admitted_text_and_tool_arguments(root):
    path = root / "config/global_config.yaml"
    config = json.loads(path.read_text("utf-8"))
    config["web"] = {"sensitive_input_check": True}
    path.write_text(json.dumps(config), "utf-8")
    calls = []
    received = []
    secret = "sk-" + "synthetic" * 4

    def work(value):
        received.append(value)
        return {"ok": True, "result": value}

    class Provider:
        def create(self, request):
            calls.append(request)
            if len(calls) == 1:
                return response(request, calls=[call(value=secret)])
            return response(request)

    events = list(run(root, Provider(), text=secret[:10], content=[{"type": "text", "text": secret[10:]}],
                      tools=[definition(root, work)]))
    assert events[-1].type == "done" and len(calls) == 2
    assert secret in "".join(text_from_content(item.content) for item in calls[0].input
                             if isinstance(item, MessageItem) and item.role == "user")
    assert received == [secret]
    assert any(secret in card.raw_payload_json for card in history(root))
    assert GuidanceInput(text=secret).text == secret
    with pytest.raises(CredentialInputError):
        check_conversation_text(secret)


@pytest.mark.parametrize("value", ["sk-learn", "token: 8192", "password: <your-password>",
                                   "-----BEGIN PRIVATE KEY----- 示例", "API_KEY: $" "{MY_LOCAL_KEY}"])
def test_examples_are_not_credentials(value):
    check_conversation_text(value)
