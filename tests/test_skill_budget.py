import json

import pytest

from mailagent_desktop.agent import context
from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.tools import ToolError, ToolResult
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.skills import load_builtin_skills
from test_agent import MESSAGES, SPECS, reply

pytestmark = pytest.mark.anyio


async def test_same_definitions_new_permissions_and_repeat():
    session = SkillSession(load_builtin_skills())
    session.check_tool("search_mail")
    with pytest.raises(ToolError, match="先用 load_skill"):
        session.check_tool("analyze_emails")
    args = '{"name":"interview-search"}'
    assert session.load(args).retain_batch
    assert not session.load(args).retain_batch
    session.check_tool("analyze_emails")
    with pytest.raises(ToolError, match="不允许"):
        session.check_tool("send_mail")
    session.check_tool("read_mail")


async def test_reused_call_ids_keep_the_first_complete_batch(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 1550)
    client = MockModelClient(reply("lookup", "lookup"), reply("lookup"),
                             reply("lookup"), reply(text="完成"))
    outputs = iter([ToolResult("技能说明", {}, retain_batch=True), ToolResult("同批", {}),
                    ToolResult("旧" * 210, {}), ToolResult("新" * 170, {})])

    async def execute(call):
        return next(outputs)

    agent = Agent(client, SPECS, execute)
    result = await agent.run(MESSAGES)
    assert result.status == "done" and not agent.protected_batches
    assert all(r["tools"] == SPECS for r in client.requests)
    final = client.requests[-1]["messages"]
    assert [m["content"] for m in final if m["role"] == "tool"] == ["技能说明", "同批", "新" * 170]
    assert context.NOTICE in final and context.request_size(final, SPECS) <= context.INPUT_BYTES
    assert "retain_batch" not in json.dumps(final)


async def test_mandatory_batches_too_large_stop_before_send(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 1000)
    client = MockModelClient(reply("lookup"), reply("lookup"), reply(text="不应调用"))
    outputs = iter([ToolResult("技能" * 80, {}, retain_batch=True), ToolResult("邮件" * 80, {})])

    async def execute(call):
        return next(outputs)

    result = await Agent(client, SPECS, execute).run(MESSAGES)
    assert result.status == "limit" and len(client.requests) == 2
    assert "技能" in result.text


async def test_search_space_reserves_pinned_batch(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 2000)
    first = {"role": "assistant", "tool_calls": [{"id": "s"}]}
    loaded = {"role": "tool", "tool_call_id": "s", "content": "技能"}
    search = {"role": "assistant", "tool_calls": [{"id": "q"}]}
    messages = [*MESSAGES, first, loaded, search]
    free = context.tool_content_budget(messages, [])
    reserved = context.tool_content_budget(messages, [], protected={id(first)})
    assert free - reserved == context.message_bytes(first) + context.message_bytes(loaded)
    assert context.tool_content_budget(messages, [], protected={id(search)}) == free
