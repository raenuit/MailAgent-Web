import json

from mailagent_desktop.agent import context
from mailagent_desktop.llm.client import check_request


def window(length):
    messages = [{"role": "system", "content": "规则"}, {"role": "user", "content": "找邮件"}]
    for i in range(4):
        name = "search_mail" if i == 1 else "read_mail"
        data = {"ref": str(i), "body": "a" * length}
        if i == 1:
            data = {"next_cursor": "P1", "items": [{"ref": "M1", "snippet": "b" * length}]}
        messages.extend([
            {"role": "assistant", "tool_calls": [{"id": str(i), "function": {"name": name}}]},
            {"role": "tool", "tool_call_id": str(i), "content": json.dumps(data)},
        ])
    return messages


def test_clear_only_eligible_evidence_and_keep_locators(monkeypatch):
    monkeypatch.setattr(context, "KEEP_BATCHES", 2)
    monkeypatch.setattr(context, "INPUT_BYTES", 256 * 1024)
    monkeypatch.setattr(context, "CLEAR_TRIGGER_TOKENS", 32_000)
    monkeypatch.setattr(context, "CLEAR_MIN_TOKENS", 6_000)
    messages = window(51000)
    result = context.fit_context(messages, [])
    check_request(result, 1)
    assert result[:3] == messages[:3] and result[6:] == messages[6:]
    assert "body" not in json.loads(result[3]["content"])
    assert "body" in json.loads(messages[3]["content"])
    page = json.loads(result[5]["content"])
    assert page["items"] == [{"ref": "M1"}] and page["next_cursor"] == "P1"
    assert context.fit_context(result, []) is result
    protected = context.fit_context(messages, [], protected={id(messages[2])})
    assert protected[3] == messages[3] and protected[5] != messages[5]


def test_clear_requires_pressure_and_sufficient_savings(monkeypatch):
    monkeypatch.setattr(context, "KEEP_BATCHES", 2)
    monkeypatch.setattr(context, "INPUT_BYTES", 256 * 1024)
    monkeypatch.setattr(context, "CLEAR_TRIGGER_TOKENS", 32_000)
    monkeypatch.setattr(context, "CLEAR_MIN_TOKENS", 6_000)
    messages = window(6000)
    assert context.fit_context(messages, []) is messages
    messages[-1]["content"] = "x" * 200000
    assert context.fit_context(messages, []) is messages
    messages[-1]["content"] = "x" * 250000
    result = context.fit_context(messages, [])
    assert len(result) == len(messages) and result[-1] == messages[-1]
    assert context.request_size(result, []) <= context.INPUT_BYTES
