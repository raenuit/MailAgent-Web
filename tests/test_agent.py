import asyncio
import json

import pytest
from openai.types.chat import ChatCompletion

from mailagent_desktop.agent import context
from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.loop import MAX_TOOLS, MAX_TURNS
from mailagent_desktop.agent.tools import ToolError, ToolResult
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.mock import MockModelClient

pytestmark = pytest.mark.anyio
SPECS = [{"type": "function", "function": {"name": "lookup"}}]
MESSAGES = [{"role": "user", "content": "private"}]


def reply(*names, text=None):
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
             for i, name in enumerate(names)]
    return ChatCompletion.model_validate({
        "id": "mock", "model": "mock", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                     "message": {"role": "assistant", "content": text, "tool_calls": calls or None}}],
    })


async def test_batch_and_correctable_error():
    async def lookup(call):
        if call.id == "c1":
            raise ToolError("请检查参数")
        return ToolResult("found", {"secret": 123})

    client = MockModelClient(reply("unknown", "lookup"), reply("lookup"), reply(text="完成"))
    agent = Agent(client, SPECS, lookup)
    events = []
    agent.subscribe(events.append)
    agent.subscribe(lambda e: pytest.fail("已取消订阅"))()
    result = await agent.run(MESSAGES)
    assert (result.model_requests, result.tool_calls, result.text) == (3, 3, "完成")
    second = client.requests[1]["messages"]
    assert [m["tool_call_id"] for m in second[-2:]] == ["c0", "c1"]
    assert "请检查参数" in second[-1]["content"]
    assert client.requests[2]["messages"][-1]["content"] == "found"
    assert "secret" not in json.dumps(client.requests)
    assert "private" not in repr(events) and "unknown" not in repr(events)
    assert [e.status for e in events if e.kind == "tool_execution_end"] == ["error", "error", "done"]
    assert events[-1].status == "done" and not agent.messages and len(MESSAGES) == 1
    with pytest.raises(RuntimeError):
        await agent.run(MESSAGES)


async def test_loop_bounds():
    async def lookup(call):
        return ToolResult("ok", {})

    client = MockModelClient(*[reply("lookup")] * MAX_TURNS)
    result = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert result.status == "limit" and result.model_requests == MAX_TURNS
    assert result.tool_calls == MAX_TURNS - 1
    client = MockModelClient(reply(*["lookup"] * MAX_TOOLS), reply("lookup"))
    result = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert result.status == "limit" and result.tool_calls == MAX_TOOLS


@pytest.mark.parametrize("failure", [PermissionError, asyncio.CancelledError, ModelError])
async def test_error_stops_and_emits_one_end(failure):
    async def fail(call):
        raise failure("auth")

    agent = Agent(MockModelClient(reply("lookup", "lookup")), SPECS, fail)
    events = []
    agent.subscribe(events.append)
    with pytest.raises(failure):
        await agent.run(MESSAGES)
    assert agent.tool_count == 1 and not agent.messages
    assert [e.kind for e in events] == ["agent_start", "turn_start", "tool_execution_start",
                                        "tool_execution_end", "turn_end", "agent_end"]
    assert events[-1].status == ("cancelled" if failure is asyncio.CancelledError else "error")


async def test_trim_whole_batches_and_reject_oversize(monkeypatch):
    from mailagent_desktop.agent import context

    monkeypatch.setattr(context, "INPUT_BYTES", 1100)
    client = MockModelClient(reply("lookup"), reply("lookup", "lookup"), reply(text="完成"))
    results = iter(["旧" * 200, "新1", "新2"])

    async def lookup(call):
        return ToolResult(next(results), {})

    messages = [{"role": "system", "content": "规则"}, *MESSAGES]
    answer = await Agent(client, SPECS, lookup).run(messages)
    assert answer.status == "done" and len(client.requests) == 3
    for req in client.requests:
        assert context.request_size(req["messages"], req["tools"]) <= context.INPUT_BYTES
    final = client.requests[-1]["messages"]
    assert final[0] == messages[0] and MESSAGES[0] in final
    assert [m["content"] for m in final if m["role"] == "tool"] == ["新1", "新2"]
    assert "裁剪" in final[1]["content"]
    monkeypatch.setattr(context, "INPUT_BYTES", 10)
    answer = await Agent(client, SPECS, lookup).run(messages)
    assert answer.status == "limit" and answer.model_requests == 0


async def test_oversized_latest_batch_stops_before_next_request():
    async def huge(call):
        return ToolResult("x" * context.INPUT_BYTES, {})

    client = MockModelClient(reply("lookup"))
    answer = await Agent(client, SPECS, huge).run(MESSAGES)
    assert answer.status == "limit" and len(client.requests) == 1


async def test_no_total_deadline(monkeypatch):
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)

    async def lookup(call):
        nonlocal now
        now += 61
        await asyncio.sleep(0)
        return ToolResult("ok", {})

    client = MockModelClient(reply("lookup"), reply(text="完成"))
    answer = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert answer.status == "done" and answer.model_requests == 2


async def test_cancel_during_tool():
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def wait(call):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    client = MockModelClient(reply("lookup", "lookup"))
    agent = Agent(client, SPECS, wait)
    events = []
    agent.subscribe(events.append)
    task = asyncio.create_task(agent.run(MESSAGES))
    await asyncio.wait_for(entered.wait(), 2)
    agent.cancel()
    agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set() and agent.tool_count == 1 and len(client.requests) == 1
    assert not agent.messages and not agent._listeners and agent._task is None
    assert events[-1].status == "cancelled"
    assert sum(e.kind == "agent_end" for e in events) == 1


async def test_cancel_between_calls():
    async def lookup(call):
        return ToolResult("ok", {})

    agent = Agent(MockModelClient(reply("lookup", "lookup")), SPECS, lookup)
    agent.subscribe(lambda e: agent.cancel() if e.kind == "tool_execution_end" else None)
    with pytest.raises(asyncio.CancelledError):
        await agent.run(MESSAGES)
    assert agent.tool_count == 1 and agent.status == "cancelled"


async def test_partial_execution_and_final_without_tools():
    async def lookup(call):
        return ToolResult("ok", {})

    client = MockModelClient(reply(*["lookup"]*(MAX_TOOLS-7)), reply(*["lookup"]*10), reply(text="已用现有结果"))
    result = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert (result.status, result.tool_calls, result.model_requests) == ("done", MAX_TOOLS, 3)
    last = client.requests[-1]
    assert last["tools"] is None and "3 次申请未执行" in last["messages"][-1]["content"]
    assert len(last["messages"][-9]["tool_calls"]) == 7
    assert len([m for m in last["messages"] if m["role"] == "tool"]) == MAX_TOOLS
    client = MockModelClient(*[reply("lookup")]*(MAX_TURNS-1), reply(text="最后一轮"))
    result = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert result.status == "done" and result.model_requests == MAX_TURNS
    assert not client.requests[-1]["tools"]


async def test_final_transport_does_not_publish_tool_markup():
    async def lookup(call):
        return ToolResult("ok", {})

    published = []

    async def publish(text):
        published.append(text)

    for content in ("<｜｜DSML｜｜ invoke name=read_mail>", "根据已查看的内容作答"):
        client = MockModelClient(reply(*["lookup"]*MAX_TOOLS), reply(text=content))
        result = await Agent(client, SPECS, lookup, on_delta=publish).run(MESSAGES)
        assert result.status == ("limit" if "DSML" in content else "done")
    assert published == ["根据已查看的内容作答"]


async def test_truncated_after_tools_one_final_attempt():
    async def lookup(call):
        return ToolResult("ok", {})

    client = MockModelClient(reply("lookup"), ModelError("truncated"), reply(text="部分结果"))
    result = await Agent(client, SPECS, lookup).run(MESSAGES)
    assert result.status == "done" and result.model_requests == 3 and result.tool_calls == 1
    assert client.requests[-1]["tools"] is None
    assert "截断" in client.requests[-1]["messages"][-1]["content"]
    client = MockModelClient(reply("lookup"), ModelError("truncated"), ModelError("truncated"))
    with pytest.raises(ModelError):
        await Agent(client, SPECS, lookup).run(MESSAGES)
    assert len(client.requests) == 3
