import asyncio
import json

import httpx
import pytest

from openai.types.chat import ChatCompletion

from mailagent_desktop.llm.client import ModelClient, ModelError
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.llm.openai_client import OpenAIClient

pytestmark = pytest.mark.anyio


def question():
    return [{"role": "user", "content": "测试"}]


def completion(content="OK", calls=None, reason="stop"):
    return {
        "id": "reply", "object": "chat.completion", "created": 1, "model": "demo",
        "choices": [{"index": 0, "finish_reason": reason,
                     "message": {"role": "assistant", "content": content, "tool_calls": calls}}],
        "usage": {"prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18},
    }


def client_for(handler, url="https://api.deepseek.com"):
    return OpenAIClient(api_key="test", base_url=url, model="demo",
                        transport=httpx.MockTransport(handler))


async def test_mock():
    reply = ChatCompletion.model_validate(completion())
    mock = MockModelClient(reply, ModelError("timeout"))
    client: ModelClient = mock
    messages = question()
    assert await client.chat(messages) is reply
    messages[0]["content"] = "另一个问题"
    with pytest.raises(ModelError, match="timeout"):
        await client.chat(messages)
    assert mock.requests[0]["messages"] == question()
    await client.aclose()
    assert mock.closed


@pytest.mark.parametrize("url", ["https://api.deepseek.com", "https://example.test/v1"])
async def test_plain_chat(url):
    def handler(request):
        assert str(request.url) == url + "/chat/completions"
        assert request.headers["authorization"] == "Bearer test"
        body = json.loads(request.content)
        assert body["messages"] == question()
        assert body["max_tokens"] == 1024
        assert body["model"] == "demo"
        if url == "https://api.deepseek.com":
            assert body["thinking"] == {"type": "disabled"}
        else:
            assert "thinking" not in body
        return httpx.Response(200, json=completion())

    client = client_for(handler, url)
    try:
        reply = await client.chat(question())
        assert isinstance(reply, ChatCompletion)
        assert reply.choices[0].message.content == "OK"
        assert reply.usage.total_tokens == 18
    finally:
        await client.aclose()


def call(ref):
    return {"type": "function", "id": ref,
            "function": {"name": "read", "arguments": json.dumps({"ref": ref})}}


async def test_tools_roundtrip():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(200, json=completion(None, [call("a"), call("b")], "tool_calls"))
        return httpx.Response(200, json=completion("完成"))

    client = client_for(handler)
    messages = [{"role": "system", "content": "测试助手"}, *question()]
    tools = [{"type": "function", "function": {"name": "read", "description": "读取",
                                               "parameters": {"type": "object"}}}]
    try:
        first = await client.chat(messages, tools=tools)
        assert sent[0]["messages"] == messages
        assert sent[0]["tools"] == tools
        message = first.choices[0].message
        assert json.loads(message.tool_calls[0].function.arguments) == {"ref": "a"}
        messages.append(message.model_dump(exclude_none=True))
        messages.append({"role": "tool", "tool_call_id": "b", "content": "结果二"})
        with pytest.raises(ValueError, match="不完整"):
            await client.chat(messages, tools=tools)
        messages.append({"role": "tool", "tool_call_id": "a", "content": "结果一"})
        final = await client.chat(messages, tools=tools)
        assert len(sent) == 2
        assert sent[1]["messages"] == messages
        assert final.choices[0].message.content == "完成"
    finally:
        await client.aclose()


@pytest.mark.parametrize("calls", [[call("a"), call("a")], [
    {"type": "function", "id": "a", "function": {"name": "read", "arguments": "{"}},
]])
async def test_invalid_calls(calls):
    client = client_for(lambda _: httpx.Response(200, json=completion(None, calls, "tool_calls")))
    try:
        with pytest.raises(ModelError, match="invalid_response"):
            await client.chat(question())
    finally:
        await client.aclose()


@pytest.mark.parametrize("case,code", [
    (401, "auth"), (429, "rate_limit"), (500, "provider"), ("timeout", "timeout"),
    ("network", "network"), ("empty", "invalid_response"), ("cut", "truncated"),
    ("bad", "invalid_response"),
])
async def test_failures(case, code):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if case == "timeout":
            raise httpx.ReadTimeout("private")
        if case == "network":
            raise httpx.ConnectError("private")
        if case == "empty":
            return httpx.Response(200, json=completion(""))
        if case == "bad":
            return httpx.Response(200, json={"invalid": "private"})
        if case == "cut":
            return httpx.Response(200, json=completion("private", reason="length"))
        return httpx.Response(case, json={"error": {"message": "private"}})

    client = client_for(handler)
    try:
        with pytest.raises(ModelError) as caught:
            await client.chat(question())
        assert str(caught.value) == code
        assert len(sent) == 1
        assert "tools" not in sent[0] and "system" not in sent[0]
    finally:
        await client.aclose()


async def test_cancel():
    started = asyncio.Event()

    async def wait(request):
        started.set()
        await asyncio.Event().wait()

    client = client_for(wait)
    task = asyncio.create_task(client.chat(question()))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await client.aclose()
