import json
from pathlib import Path

import pytest
from mcp import types
from openai.types.chat import ChatCompletion

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.mcp_client import (
    ALWAYS_BLOCKED_TOOLS,
    CALL_TOOL_NAME,
    CALL_TOOL_SPEC,
    DELETE_TOOLS,
    DEFAULT_LOCAL_SERVER_EXE,
    DESCRIBE_TOOL_NAME,
    DESCRIBE_TOOL_SPEC,
    MCPServerConfig,
    MCPToolBridge,
    SAFE_TOOLS,
    SEND_TOOLS,
    allowed_tool_names,
    mcp_mode_enabled,
    mcp_progressive_enabled,
    open_mcp_bridge,
)
from mailagent_desktop.assistant.mcp_service import run_mcp_agent
from mailagent_desktop.assistant.tools import calculate
from mailagent_desktop.llm.mock import MockModelClient

pytestmark = pytest.mark.anyio


def _reply(*calls, text=None):
    tool_calls = [
        {"id": f"c{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        for i, (name, args) in enumerate(calls)
    ]
    return ChatCompletion.model_validate({
        "id": "mock", "model": "mock", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "tool_calls" if tool_calls else "stop",
                     "message": {"role": "assistant", "content": text, "tool_calls": tool_calls or None}}],
    })


def test_allowed_tool_names_and_env_parsing(monkeypatch):
    default_set = allowed_tool_names()
    assert default_set == SAFE_TOOLS
    assert not (default_set & SEND_TOOLS)
    assert not (default_set & DELETE_TOOLS)
    assert not (default_set & ALWAYS_BLOCKED_TOOLS)

    send_set = allowed_tool_names(allow_send=True)
    assert SEND_TOOLS <= send_set and not (send_set & ALWAYS_BLOCKED_TOOLS)

    monkeypatch.delenv("MAILAGENT_MCP_ENABLED", raising=False)
    assert not mcp_mode_enabled()
    monkeypatch.setenv("MAILAGENT_MCP_ENABLED", "1")
    assert mcp_mode_enabled()


class _FakeSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "list_available_accounts":
            return types.CallToolResult(content=[types.TextContent(type="text", text='[{"account_name":"qq"}]')])
        if name == "get_emails_content":
            return types.CallToolResult(content=[types.TextContent(type="text", text="正文内容")])
        if name == "save_draft":
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"saved":true}')])
        return types.CallToolResult(content=[types.TextContent(type="text", text="boom")], is_error=True)


def _fake_tool(name):
    return types.Tool(name=name, description=f"desc {name}", input_schema={"type": "object", "properties": {}})


async def test_bridge_filters_tools_forces_unread_and_runs_hooks():
    fake_session = _FakeSession()
    raw_tools = [_fake_tool(n) for n in (
        "list_available_accounts", "get_emails_content", "save_draft",
        "send_email", "delete_emails", "email_command",
    )]
    bridge = MCPToolBridge(fake_session, raw_tools)
    assert bridge.tool_names == {"list_available_accounts", "get_emails_content", "save_draft"}

    # 强制 mark_as_read=False
    res = await bridge.call_tool("get_emails_content", '{"account_name":"qq","email_ids":["1"],"mark_as_read":true}')
    assert res.content == "正文内容"
    assert fake_session.calls[-1] == ("get_emails_content", {"account_name": "qq", "email_ids": ["1"], "mark_as_read": False})

    # 禁止高危工具
    with pytest.raises(ToolError, match="未开放"):
        await bridge.call_tool("send_email", "{}")
    with pytest.raises(ToolError, match="未开放"):
        await bridge.call_tool("email_command", "{}")

    # Agent + HookRegistry 完整联动：draft_secret_guard 拦截授权码，no_fake_send 拦截谎称发送
    client = MockModelClient(
        _reply(("save_draft", {"account_name": "qq", "subject": "授权", "body": "我的授权码是 abcd1234efgh"})),
        _reply(text="邮件已为您发送！"),
        _reply(text="当前未开放发信工具，也没有保存草稿。"),
    )
    answer = await run_mcp_agent(client, bridge, "把授权码保存为草稿并发送", progressive=False)
    assert answer.text == "当前未开放发信工具，也没有保存草稿。"
    assert "敏感信息" in client.requests[1]["messages"][-1]["content"]
    assert "发送状态修正" in client.requests[2]["messages"][-1]["content"]
    assert all(name != "save_draft" for name, _ in fake_session.calls)


@pytest.mark.skipif(not DEFAULT_LOCAL_SERVER_EXE.exists(), reason="本地未安装 mcp-email-server")
async def test_real_mcp_email_server_stdio_handshake(tmp_path: Path):
    # 使用临时空配置文件，不碰任何真实邮箱账号或系统钥匙串。
    cfg_file = tmp_path / "empty.toml"
    cfg_file.write_text("", encoding="utf-8")
    env = {
        "MCP_EMAIL_SERVER_CONFIG_PATH": str(cfg_file),
        "PYTHONUTF8": "1",
    }
    config = MCPServerConfig(command=str(DEFAULT_LOCAL_SERVER_EXE), args=("stdio",), env=env)
    async with open_mcp_bridge(config) as bridge:
        assert "mcp-email-server" in bridge.server_name.lower() or len(bridge.raw_tool_names) >= 10
        assert "list_available_accounts" in bridge.tool_names
        assert "list_emails_metadata" in bridge.tool_names
        assert "get_emails_content" in bridge.tool_names
        assert not (bridge.tool_names & SEND_TOOLS)
        assert not (bridge.tool_names & DELETE_TOOLS)
        assert not (bridge.tool_names & ALWAYS_BLOCKED_TOOLS)

        res = await bridge.call_tool("list_available_accounts", "{}")
        assert res.content is not None
        with pytest.raises(ToolError, match="未开放"):
            await bridge.call_tool("send_email", "{}")

        # 实测渐进式披露相比全量预加载的初始工具定义字节节省。
        full_bytes = len(json.dumps([*bridge.tools, calculate.SPEC], ensure_ascii=False).encode("utf-8"))
        prog_bytes = len(
            json.dumps([DESCRIBE_TOOL_SPEC, CALL_TOOL_SPEC, calculate.SPEC], ensure_ascii=False).encode("utf-8")
        ) + len(bridge.tool_catalog_prompt().encode("utf-8"))
        print(f"\n[Progressive Disclosure] full={full_bytes}B vs progressive={prog_bytes}B (saved {(1 - prog_bytes / full_bytes) * 100:.1f}%)")
        assert prog_bytes < full_bytes


async def test_progressive_disclosure_and_hook_unwrap():
    fake_session = _FakeSession()
    raw_tools = [_fake_tool(n) for n in (
        "list_available_accounts", "get_emails_content", "save_draft", "send_email", "email_command",
    )]
    bridge = MCPToolBridge(fake_session, raw_tools)

    client = MockModelClient(
        # 1. 按需查看合法工具 Schema
        _reply((DESCRIBE_TOOL_NAME, {"name": "get_emails_content"})),
        # 2. 试图窥探或调用被禁工具
        _reply((DESCRIBE_TOOL_NAME, {"name": "send_email"})),
        _reply((CALL_TOOL_NAME, {"name": "send_email", "arguments": {}})),
        # 3. 试图通过 call_mcp_tool 绕过 draft_secret_guard 保存授权码
        _reply((CALL_TOOL_NAME, {
            "name": "save_draft",
            "arguments": {"account_name": "qq", "subject": "授权", "body": "我的授权码是 abcd1234efgh"},
        })),
        # 4. 正常通过 call_mcp_tool 调 get_emails_content（仍应强制 mark_as_read=False）
        _reply((CALL_TOOL_NAME, {
            "name": "get_emails_content",
            "arguments": {"account_name": "qq", "email_ids": ["1"], "mark_as_read": True},
        })),
        # 5. 没保存草稿却谎称已保存，仍应被 no_fake_draft_saved 拦截
        _reply(text="草稿已为您保存到本机。"),
        _reply(text="已读取邮件正文，未保存草稿。"),
    )
    answer = await run_mcp_agent(client, bridge, "查看邮件", progressive=True)
    assert answer.text == "已读取邮件正文，未保存草稿。"

    # 模型每轮看到的工具列表始终只有 3 个（2 个元工具 + calculate），绝不含全量 Schema
    for req in client.requests[:-1]:
        assert {t["function"]["name"] for t in req["tools"]} == {DESCRIBE_TOOL_NAME, CALL_TOOL_NAME, "calculate"}
    catalog = client.requests[0]["messages"][0]["content"]
    assert "list_available_accounts" in catalog and "send_email" not in catalog and "email_command" not in catalog

    assert '"parameters"' in client.requests[1]["messages"][-1]["content"]
    assert "未开放" in client.requests[2]["messages"][-1]["content"]
    assert "未开放" in client.requests[3]["messages"][-1]["content"]
    assert "敏感信息" in client.requests[4]["messages"][-1]["content"]
    assert "草稿状态修正" in client.requests[6]["messages"][-1]["content"]
    assert fake_session.calls == [
        ("get_emails_content", {"account_name": "qq", "email_ids": ["1"], "mark_as_read": False}),
    ]


def test_progressive_env_toggle(monkeypatch):
    monkeypatch.delenv("MAILAGENT_MCP_PROGRESSIVE", raising=False)
    assert mcp_progressive_enabled() is True
    monkeypatch.setenv("MAILAGENT_MCP_PROGRESSIVE", "0")
    assert mcp_progressive_enabled() is False
