import json
from pathlib import Path

import httpx
import pytest
from openai.types.chat import ChatCompletion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant import settings as model_settings
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.mcp_client import (
    ALWAYS_BLOCKED_TOOLS,
    CALL_TOOL_NAME,
    CALL_TOOL_SPEC,
    DELETE_TOOLS,
    DEFAULT_LOCAL_SERVER_EXE,
    DESCRIBE_TOOL_NAME,
    DESCRIBE_TOOL_SPEC,
    MCPBridgePool,
    MCPServerConfig,
    MCPToolBridge,
    SAFE_TOOLS,
    SEARCH_TOOLS_NAME,
    SEARCH_TOOLS_SPEC,
    SEND_TOOLS,
    allowed_tool_names,
    mcp_progressive_enabled,
    open_mcp_bridge,
)
from mailagent_desktop.assistant.mcp_service import ask_mail_mcp, run_mcp_agent
from mailagent_desktop.assistant.models import ChatContextItem, ChatConversation, ModelSettings
from mailagent_desktop.assistant.tools import calculate
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.memory.models import Memory, MemorySettings
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, init_database
from mailagent_desktop.web.app import create_app
from mcp_helpers import FakeMCPSession, ORIGIN, make_fake_bridge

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


def test_allowed_tool_names_and_progressive_toggle(monkeypatch):
    default_set = allowed_tool_names()
    assert default_set == SAFE_TOOLS
    assert not (default_set & SEND_TOOLS)
    assert not (default_set & DELETE_TOOLS)
    assert not (default_set & ALWAYS_BLOCKED_TOOLS)

    send_set = allowed_tool_names(allow_send=True)
    assert SEND_TOOLS <= send_set and not (send_set & ALWAYS_BLOCKED_TOOLS)

    monkeypatch.delenv("MAILAGENT_MCP_PROGRESSIVE", raising=False)
    assert mcp_progressive_enabled() is True
    monkeypatch.setenv("MAILAGENT_MCP_PROGRESSIVE", "0")
    assert mcp_progressive_enabled() is False


async def test_bridge_filters_tools_forces_unread_and_runs_hooks():
    bridge = make_fake_bridge((
        "list_available_accounts", "get_emails_content", "save_draft",
        "send_email", "delete_emails", "email_command",
    ))
    assert bridge.tool_names == {"list_available_accounts", "get_emails_content", "save_draft"}

    res = await bridge.call_tool("get_emails_content", '{"account_name":"qq","email_ids":["1"],"mark_as_read":true}')
    assert "正文内容" in res.content
    assert bridge.session.calls[-1] == ("get_emails_content", {"account_name": "qq", "email_ids": ["1"], "mark_as_read": False})

    with pytest.raises(ToolError, match="未开放"):
        await bridge.call_tool("send_email", "{}")
    with pytest.raises(ToolError, match="未开放"):
        await bridge.call_tool("email_command", "{}")

    client = MockModelClient(
        _reply(("save_draft", {"account_name": "qq", "subject": "授权", "body": "我的授权码是 abcd1234efgh"})),
        _reply(text="邮件已为您发送！"),
        _reply(text="当前未开放发信工具，也没有保存草稿。"),
    )
    answer = await run_mcp_agent(client, bridge, "把授权码保存为草稿并发送", progressive=False)
    assert answer.text == "当前未开放发信工具，也没有保存草稿。"
    assert "敏感信息" in client.requests[1]["messages"][-1]["content"]
    assert "发送状态修正" in client.requests[2]["messages"][-1]["content"]
    assert all(name != "save_draft" for name, _ in bridge.session.calls)


@pytest.mark.skipif(not DEFAULT_LOCAL_SERVER_EXE.exists(), reason="本地未安装 mcp-email-server")
async def test_real_mcp_email_server_stdio_handshake(tmp_path: Path):
    cfg_file = tmp_path / "empty.toml"
    cfg_file.write_text("", encoding="utf-8")
    config = MCPServerConfig(
        command=str(DEFAULT_LOCAL_SERVER_EXE),
        args=("stdio",),
        env={"MCP_EMAIL_SERVER_CONFIG_PATH": str(cfg_file), "PYTHONUTF8": "1"},
    )
    async with open_mcp_bridge(config) as bridge:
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

        full_bytes = len(json.dumps([*bridge.tools, calculate.SPEC], ensure_ascii=False).encode("utf-8"))
        prog_bytes = len(
            json.dumps([SEARCH_TOOLS_SPEC, DESCRIBE_TOOL_SPEC, CALL_TOOL_SPEC, calculate.SPEC], ensure_ascii=False).encode("utf-8")
        ) + len(bridge.tool_catalog_prompt().encode("utf-8"))
        assert prog_bytes < full_bytes
        print(f"\n[Progressive Disclosure + search_mcp_tools] full={full_bytes}B vs progressive={prog_bytes}B (saved {(1 - prog_bytes / full_bytes) * 100:.1f}%)")


async def test_search_mcp_tools_verb_server_chinese_and_blocked():
    from mcp import types

    raw = [
        types.Tool(name="list_available_accounts", description="List email accounts.", input_schema={"type": "object", "properties": {}}),
        types.Tool(name="list_emails_metadata", description="List email metadata.", input_schema={"type": "object", "properties": {"mailbox_role": {"type": "string", "description": "drafts, sent"}}}),
        types.Tool(name="get_emails_content", description="Get email body content.", input_schema={"type": "object", "properties": {"email_ids": {"type": "array"}}}),
        types.Tool(name="save_draft", description="Save a new draft email without sending.", input_schema={"type": "object", "properties": {"subject": {"type": "string"}, "body": {"type": "string"}}}),
        types.Tool(name="update_draft", description="Revise one verified draft.", input_schema={"type": "object", "properties": {"email_id": {"type": "string"}}}),
        types.Tool(name="send_email", description="Send email immediately.", input_schema={"type": "object", "properties": {}}),
        types.Tool(name="email_command", description="Raw command.", input_schema={"type": "object", "properties": {}}),
    ]
    bridge = MCPToolBridge(FakeMCPSession(), raw, server_name="mcp-email-server")

    # 1. 搜具体动词 "draft"：统一返回全部匹配的紧凑 {name, server, summary}（不截断、不含 parameters），绝不暴露被禁工具
    assert "limit" not in SEARCH_TOOLS_SPEC["function"]["parameters"]["properties"]
    verb = json.loads(bridge.search_tools('{"query":"draft"}').content)
    assert verb["server_filter"] is None
    assert verb["total"] == len(verb["tools"]) == 3
    names = [t["name"] for t in verb["tools"]]
    assert names[:2] == ["save_draft", "update_draft"]
    assert "list_emails_metadata" in names  # 参数 mailbox_role 含 drafts
    assert all(set(t.keys()) == {"name", "server", "summary"} for t in verb["tools"])
    assert "send_email" not in names and "email_command" not in names

    # 2. 中文关键词 "草稿" 也能命中 draft，返回同样结构
    zh = json.loads(bridge.search_tools('{"query":"草稿"}').content)
    assert zh["total"] == len(zh["tools"]) >= 2
    assert zh["tools"][0]["name"] in ("save_draft", "update_draft")
    assert all("parameters" not in t for t in zh["tools"])

    # 3. 搜服务名 "mail" 或 "*"：返回完全一致的紧凑清单，不塞完整 parameters
    listed = json.loads(bridge.search_tools('{"query":"mail"}').content)
    starred = json.loads(bridge.search_tools('{"query":"*"}').content)
    assert listed == starred
    assert listed["total"] == len(listed["tools"]) == 5
    listed_names = {t["name"] for t in listed["tools"]}
    assert "save_draft" in listed_names and "send_email" not in listed_names
    assert all(set(t.keys()) == {"name", "server", "summary"} for t in listed["tools"])

    # 4. 搜被禁工具或未知服务名：统一返回空 tools + total=0 + 提示
    blocked = json.loads(bridge.search_tools('{"query":"email_command"}').content)
    assert blocked["total"] == 0 and blocked["tools"] == []
    assert "available_servers" in blocked and "hint" in blocked

    unknown_srv = json.loads(bridge.search_tools('{"query":"draft","server":"calendar"}').content)
    assert unknown_srv["server_filter"] == "calendar"
    assert unknown_srv["total"] == 0 and unknown_srv["tools"] == []
    assert "available_servers" in unknown_srv and "hint" in unknown_srv


async def test_progressive_disclosure_and_hook_unwrap():
    bridge = make_fake_bridge(("list_available_accounts", "get_emails_content", "save_draft", "send_email", "email_command"))
    client = MockModelClient(
        _reply((SEARCH_TOOLS_NAME, {"query": "content"})),
        _reply((DESCRIBE_TOOL_NAME, {"name": "get_emails_content"})),
        _reply((DESCRIBE_TOOL_NAME, {"name": "send_email"})),
        _reply((CALL_TOOL_NAME, {"name": "send_email", "arguments": {}})),
        _reply((CALL_TOOL_NAME, {
            "name": "save_draft",
            "arguments": {"account_name": "qq", "subject": "授权", "body": "我的授权码是 abcd1234efgh"},
        })),
        _reply((CALL_TOOL_NAME, {
            "name": "get_emails_content",
            "arguments": {"account_name": "qq", "email_ids": ["1"], "mark_as_read": True},
        })),
        _reply(text="草稿已为您保存到本机。"),
        _reply(text="已读取邮件正文，未保存草稿。"),
    )
    answer = await run_mcp_agent(client, bridge, "查看邮件", progressive=True)
    assert answer.text == "已读取邮件正文，未保存草稿。"

    for req in client.requests[:-1]:
        assert {t["function"]["name"] for t in req["tools"]} == {SEARCH_TOOLS_NAME, DESCRIBE_TOOL_NAME, CALL_TOOL_NAME, "calculate"}
    catalog = client.requests[0]["messages"][0]["content"]
    # system 只含服务级摘要，不预塞全部工具名或被禁工具
    assert "mcp-email-server" in catalog and "list_available_accounts" not in catalog
    assert "send_email" not in catalog and "email_command" not in catalog
    assert "get_emails_content" in client.requests[1]["messages"][-1]["content"]
    assert '"parameters"' not in client.requests[1]["messages"][-1]["content"]
    assert '"parameters"' in client.requests[2]["messages"][-1]["content"]
    assert "未开放" in client.requests[3]["messages"][-1]["content"]
    assert "未开放" in client.requests[4]["messages"][-1]["content"]
    assert "敏感信息" in client.requests[5]["messages"][-1]["content"]
    assert "草稿状态修正" in client.requests[7]["messages"][-1]["content"]
    assert bridge.session.calls == [
        ("get_emails_content", {"account_name": "qq", "email_ids": ["1"], "mark_as_read": False}),
    ]


async def test_search_dedup_and_reply_requires_read_mail_in_progressive_mode():
    from mcp import types

    failed_once = {"done": False}

    async def handler(name, _args):
        if name == "list_emails_metadata":
            if not failed_once["done"]:
                failed_once["done"] = True
                return types.CallToolResult(content=[types.TextContent(type="text", text="timeout")], is_error=True)
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"emails":[{"id":"1"}]}')])
        if name == "get_emails_content":
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"body":"hi"}')])
        return types.CallToolResult(content=[types.TextContent(type="text", text='{"saved":true}')])

    bridge = make_fake_bridge(("list_emails_metadata", "get_emails_content", "save_draft"), handler=handler)
    search_args = {"account_name": "qq", "subject": "面试"}
    reply_args = {"account_name": "qq", "subject": "Re: 面试", "body": "收到，准时参加", "in_reply_to": "<m1@test>"}

    client = MockModelClient(
        _reply((CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": search_args})),
        _reply((CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": search_args})),
        _reply((CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": search_args})),
        _reply((CALL_TOOL_NAME, {"name": "save_draft", "arguments": reply_args})),
        _reply((CALL_TOOL_NAME, {"name": "get_emails_content", "arguments": {"account_name": "qq", "email_ids": ["1"]}})),
        _reply((CALL_TOOL_NAME, {"name": "save_draft", "arguments": reply_args})),
        _reply(text="草稿已保存到本机。"),
    )
    answer = await run_mcp_agent(client, bridge, "找面试并起草回复", progressive=True)
    assert answer.text == "草稿已保存到本机。"
    assert "完全相同的 list_emails_metadata" in client.requests[3]["messages"][-1]["content"]
    assert "get_emails_content" in client.requests[4]["messages"][-1]["content"]
    assert [n for n, _ in bridge.session.calls] == [
        "list_emails_metadata", "list_emails_metadata", "get_emails_content", "save_draft",
    ]


@pytest.mark.skipif(not DEFAULT_LOCAL_SERVER_EXE.exists(), reason="本地未安装 mcp-email-server")
async def test_mcp_bridge_pool_reuses_real_server_and_closes_cleanly(tmp_path: Path):
    cfg_file = tmp_path / "empty.toml"
    cfg_file.write_text("", encoding="utf-8")
    config = MCPServerConfig(
        command=str(DEFAULT_LOCAL_SERVER_EXE),
        args=("stdio",),
        env={"MCP_EMAIL_SERVER_CONFIG_PATH": str(cfg_file), "PYTHONUTF8": "1"},
    )
    pool = MCPBridgePool()
    try:
        first = await pool.get_bridge(config)
        second = await pool.get_bridge(config)
        assert first is second
        assert pool.status(config)["connected"] is True
        res = await first.call_tool("list_available_accounts", "{}")
        assert res.content is not None
    finally:
        await pool.close()
    assert pool.status(config)["connected"] is False


async def test_ask_mail_mcp_multiturn_context_memory_and_history_tools(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "mailagent_mcp.sqlite3"
    init_database(db_path)
    engine = create_engine(db_path)
    try:
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        conv_id = "a" * 32
        async with sessions.begin() as db:
            db.add(ModelSettings(id=1, revision="r1", base_url="http://127.0.0.1:9999/v1", model="mock", key_ciphertext=b""))
            ms = await db.get(MemorySettings, 1)
            ms.enabled = True
            ms.confirmed_base_url = "http://127.0.0.1:9999/v1"
            ms.revision += 1
            db.add(Memory(title="语气偏好", category="preference", content="回复简洁礼貌", source="manual"))
            db.add(ChatConversation(id=conv_id, title="MCP 测试会话", confirmed_base_url="http://127.0.0.1:9999/v1"))

        bridge = make_fake_bridge(("list_emails_metadata", "get_emails_content", "save_draft"))
        skills = load_builtin_skills()

        c1 = MockModelClient(
            _reply(("list_conversations", {}), ("search_history", {"keyword": "测试"}), ("calculate", {"expression": "1 + 2"})),
            _reply((CALL_TOOL_NAME, {"name": "get_emails_content", "arguments": {"account_name": "qq", "email_ids": ["1"]}})),
            _reply(text="第一轮已读完正文。"),
        )
        monkeypatch.setattr(model_settings, "OpenAIClient", lambda **_kw: c1)
        run1 = ChatRun()
        f1 = FollowUp(conversation_id=conv_id, request_id="1" * 32, expected_last_turn_id=None, compact=True)
        ans1 = await ask_mail_mcp(sessions, "读一下第一封", run=run1, follow=f1, skills=skills, bridge=bridge)
        assert ans1.text == "第一轮已读完正文。" and run1.turn_id is not None

        emitted_activities = []
        while not run1.queue.empty():
            ev, payload = run1.queue.get_nowait()
            if ev == "activity":
                emitted_activities.append(payload)
        assert {"kind": "history", "tool": "list_conversations"} in emitted_activities
        assert {"kind": "history", "tool": "search_history", "detail": "测试"} in emitted_activities
        assert {"kind": "calculate", "detail": "1 + 2"} in emitted_activities
        assert {"kind": "mcp", "tool": "get_emails_content"} in emitted_activities

        tool_names = {t["function"]["name"] for t in c1.requests[0]["tools"]}
        assert {SEARCH_TOOLS_NAME, DESCRIBE_TOOL_NAME, CALL_TOOL_NAME, "calculate", "load_skill",
                "list_conversations", "search_history", "read_history"} <= tool_names
        assert any("回复简洁礼貌" in (m.get("content") or "") for m in c1.requests[0]["messages"])

        c2 = MockModelClient(
            _reply((CALL_TOOL_NAME, {
                "name": "save_draft",
                "arguments": {"account_name": "qq", "subject": "Re: 测试", "body": "好的", "in_reply_to": "<m1@test>"},
            })),
            _reply(text="草稿已保存。"),
        )
        monkeypatch.setattr(model_settings, "OpenAIClient", lambda **_kw: c2)
        run2 = ChatRun()
        f2 = FollowUp(conversation_id=conv_id, request_id="2" * 32, expected_last_turn_id=run1.turn_id, compact=True)
        ans2 = await ask_mail_mcp(sessions, "帮我起草回复", run=run2, follow=f2, skills=skills, bridge=bridge)
        assert ans2.text == "草稿已保存。"

        assert c1.requests[0]["messages"][0]["content"] == c2.requests[0]["messages"][0]["content"]
        assert c1.requests[0]["tools"] == c2.requests[0]["tools"]
        assert any(name == "save_draft" for name, _ in bridge.session.calls)

        async with sessions() as db:
            items = list(await db.scalars(select(ChatContextItem).where(ChatContextItem.conversation_id == conv_id)))
            assert len(items) >= 4
    finally:
        await engine.dispose()


async def test_parallel_read_only_mcp_calls_and_serial_writes():
    import asyncio
    from mcp import types

    in_flight = 0
    max_in_flight = 0
    save_draft_overlap = False
    both_started = asyncio.Event()
    list_started = 0
    order: list[str] = []

    async def handler(name, args):
        nonlocal in_flight, max_in_flight, save_draft_overlap, list_started
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if name == "save_draft" and in_flight > 1:
            save_draft_overlap = True
        try:
            if name == "list_emails_metadata":
                box = args.get("mailbox", "default")
                order.append(f"start:{box}")
                list_started += 1
                if list_started == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=2.0)
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({"mailbox": box}))])
            order.append(f"start:{name}")
            await asyncio.sleep(0.01)
            return types.CallToolResult(content=[types.TextContent(type="text", text='{"saved":true}')])
        finally:
            in_flight -= 1

    bridge = make_fake_bridge(("list_emails_metadata", "save_draft"), handler=handler)
    client = MockModelClient(
        _reply(
            (CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": {"account_name": "qq", "mailbox": "INBOX"}}),
            (CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": {"account_name": "qq", "mailbox": "Sent"}}),
            (CALL_TOOL_NAME, {"name": "save_draft", "arguments": {"account_name": "qq", "subject": "hi", "body": "ok"}}),
        ),
        _reply(text="完成。"),
    )
    answer = await run_mcp_agent(client, bridge, "并发查收发件并建草稿", progressive=True)
    assert answer.text == "完成。"
    assert max_in_flight == 2
    assert save_draft_overlap is False
    # 返回消息仍按模型申请顺序排列（INBOX -> Sent -> save_draft）
    tool_msgs = [m for m in client.requests[1]["messages"] if m.get("role") == "tool"]
    assert "INBOX" in tool_msgs[0]["content"]
    assert "Sent" in tool_msgs[1]["content"]
    assert "saved" in tool_msgs[2]["content"]

    # 同一并发批次出现两条完全相同的 list_emails_metadata 时，第 2 条仍会被 search_dedup_guard 拦截。
    dedup_bridge = make_fake_bridge(("list_emails_metadata",))
    dup_args = {"account_name": "qq", "mailbox": "Sent", "page_size": 3}
    dup_client = MockModelClient(
        _reply(
            (CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": dup_args}),
            (CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": dup_args}),
        ),
        _reply(text="只查了一次。"),
    )
    dup_answer = await run_mcp_agent(dup_client, dedup_bridge, "同批重复查", progressive=True)
    assert dup_answer.text == "只查了一次。"
    assert len(dedup_bridge.session.calls) == 1
    dup_msgs = [m for m in dup_client.requests[1]["messages"] if m.get("role") == "tool"]
    assert "完全相同的 list_emails_metadata" in dup_msgs[1]["content"]


async def test_fastapi_status_and_mcp_status_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        assert (tmp_path / "mailagent_mcp.sqlite3").is_file()
        assert not (tmp_path / "mailagent.sqlite3").exists()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            st = (await client.get("/api/status")).json()
            assert st == {"status": "ok", "app": "MailAgent MCP", "mode": "mcp"}
            mcp_st = (await client.get("/api/assistant/mcp-status")).json()
            assert mcp_st["enabled"] is True and mcp_st["connected"] is False
            assert isinstance(mcp_st["tools"], list)
