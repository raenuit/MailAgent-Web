import json
from unittest.mock import Mock

import httpx
from mcp import types
from openai.types.chat import ChatCompletion
import pytest

from mailagent_desktop.assistant import settings
from mailagent_desktop.assistant.mcp_client import MCPToolBridge
from mailagent_desktop.assistant.models import ModelSettings
from mailagent_desktop.web.app import create_app

ORIGIN = "http://127.0.0.1:8765"
URL = "/api/assistant/chat"
HISTORY = "/api/assistant/conversations"
MEM = "/api/memories"
ENDPOINT = "http://localhost:11434/v1"
PREF = {"title": "地点", "category": "preference", "content": "偏好青海湖附近的岗位"}


def reply(text="OK", *calls):
    tool_calls = [
        {"id": f"c{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        for i, (name, args) in enumerate(calls)
    ]
    return ChatCompletion.model_validate({
        "id": "mock", "object": "chat.completion", "created": 1, "model": "mock",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if tool_calls else "stop",
                     "message": {"role": "assistant", "content": None if tool_calls else text,
                                 "tool_calls": tool_calls or None}}],
    })


def frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return [(line.splitlines()[0][7:], json.loads(line.splitlines()[1][6:]))
            for line in response.text.strip().split("\n\n")]


class FakeMCPSession:
    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self._handler is not None:
            return await self._handler(name, arguments)
        if name == "list_available_accounts":
            return types.CallToolResult(content=[types.TextContent(type="text", text='[{"account_name":"qq"}]')])
        if name == "list_emails_metadata":
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"emails":[{"id":"1","subject":"面试"}]}')])
        if name == "get_emails_content":
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"body":"正文内容"}')])
        if name == "save_draft":
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"saved":true}')])
        return types.CallToolResult(content=[types.TextContent(type="text", text="boom")], is_error=True)


def make_fake_bridge(names=("list_available_accounts", "list_emails_metadata", "get_emails_content", "save_draft"),
                     handler=None) -> MCPToolBridge:
    raw = [types.Tool(name=n, description=f"desc {n}", input_schema={"type": "object", "properties": {}})
           for n in names]
    return MCPToolBridge(FakeMCPSession(handler), raw)


async def create_conv(client) -> str:
    response = await client.post(HISTORY)
    assert response.status_code == 200
    return response.json()["conversation_id"]


def ask_payload(key: str, question: str, previous=None, n=1, *, compact=False, ignore_memory=False):
    return {
        "question": question,
        "follow": {
            "conversation_id": key,
            "request_id": f"{n:032x}",
            "expected_last_turn_id": previous,
            "compact": compact,
            "ignore_memory": ignore_memory,
        },
    }


async def enable_memory(client):
    state = (await client.post(MEM, json=PREF)).json()
    change = dict(enabled=True, revision=state["settings"]["revision"], confirmed_base_url=ENDPOINT)
    assert (await client.put(MEM + "/settings", json=change)).status_code == 200


@pytest.fixture
async def mcp_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    factory = Mock()
    monkeypatch.setattr(settings, "OpenAIClient", factory)
    bridge = make_fake_bridge()
    app = create_app()
    async with app.router.lifespan_context(app):
        sessions = app.state.sessions
        async with sessions.begin() as db:
            db.add(ModelSettings(id=1, revision="r1", base_url=ENDPOINT, model="mock", key_ciphertext=b""))
        # 注入内存 Fake Bridge，绝不拉起外部子进程或连接真实邮箱。
        async def _fake_get_bridge(_config=None):
            return bridge
        app.state.mcp_pool.get_bridge = _fake_get_bridge
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            yield client, sessions, factory, bridge
