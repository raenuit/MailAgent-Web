"""用事件控制完成次序，不依赖机器运行速度。"""
import asyncio
import json

import pytest
from sqlalchemy import delete

from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.loop import MAX_PARALLEL_READS
from mailagent_desktop.agent.tools import ToolError, ToolResult
from mailagent_desktop.assistant import settings
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.models import AIGrant
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.tools import read_mail, search_mail
from mailagent_desktop.llm.mock import MockModelClient
from test_agent import MESSAGES, reply
from test_mail_tools import sessions

pytestmark = pytest.mark.anyio
SPECS = [{"type": "function", "function": {"name": name}} for name in (
    "read_mail", "search_mail", "load_skill", "read_draft", "save_draft", "analyze_emails")]


@pytest.mark.parametrize("barrier", ["load_skill", "read_draft", "save_draft", "analyze_emails",
                                     "search_mail"])
async def test_stateful_barriers_and_ordered_results(barrier):
    batch = reply("read_mail", "search_mail", barrier, "search_mail", "read_mail")
    if barrier == "search_mail":
        batch.choices[0].message.tool_calls[2].function.arguments = '{"cursor":"P0123456789abcdef"}'
    client = MockModelClient(batch, reply(text="完成"))
    complete = []
    gates = [asyncio.Event(), asyncio.Event()]

    async def execute(call):
        index = int(call.id[1:])
        if index == 2:
            assert complete == [1, 0]
        else:
            if index > 2:
                assert complete[:3] == [1, 0, 2]
            gate = gates[index // 3]
            if index in (0, 3):
                await gate.wait()
            else:
                gate.set()
        complete.append(index)
        if index == 1:
            raise ToolError("可纠正")
        return ToolResult(str(index), {})

    async with asyncio.timeout(5):
        result = await Agent(client, SPECS, execute).run(MESSAGES)
    assert result.tool_calls == 5 and complete == [1, 0, 2, 4, 3]
    outputs = client.requests[1]["messages"][-5:]
    assert [m["tool_call_id"] for m in outputs] == [f"c{i}" for i in range(5)]
    assert [m["content"] for m in outputs] == ["0", "工具调用失败，可纠正", "2", "3", "4"]


@pytest.mark.parametrize("stop", ["cancel", "revoke", "failure"])
async def test_stop_drains_siblings_and_skips_queued_reads_and_write(stop):
    started = set()
    closed = set()
    ready = asyncio.Event()
    revoked = False
    events = []

    async def check():
        if revoked:
            raise PermissionError

    async def execute(call):
        nonlocal revoked
        started.add(call.id)
        if len(started) == MAX_PARALLEL_READS:
            ready.set()
        try:
            await ready.wait()
            if call.id == "c0" and stop != "cancel":
                if stop == "failure":
                    raise RuntimeError("database")
                revoked = True
                return ToolResult("不可发布", {})
            await asyncio.Event().wait()
        finally:
            closed.add(call.id)

    from mailagent_desktop.agent.hooks import HookRegistry
    client = MockModelClient(reply(*["read_mail"] * (MAX_PARALLEL_READS + 1), "save_draft"))
    agent = Agent(client, SPECS, execute, hooks=HookRegistry(check_access=check))
    agent.subscribe(events.append)
    async with asyncio.timeout(5):
        task = asyncio.create_task(agent.run(MESSAGES))
        await ready.wait()
        if stop == "cancel":
            agent.cancel()
        with pytest.raises({"cancel": asyncio.CancelledError, "revoke": PermissionError,
                            "failure": RuntimeError}[stop]):
            await task
    assert started == closed == {f"c{i}" for i in range(MAX_PARALLEL_READS)}
    assert len(client.requests) == 1 and not agent.messages
    assert [e.status for e in events if e.kind == "tool_execution_end"] == ["error"] * MAX_PARALLEL_READS


async def test_real_queries_overlap_and_publish_in_order(sessions, monkeypatch):
    original_search, original_read = search_mail.list_emails, read_mail.get_email
    searched, read = asyncio.Event(), asyncio.Event()
    db_sessions = []

    async def reverse_search(db, **kwargs):
        db_sessions.append(db)
        if kwargs["q"] == "通知5":
            await searched.wait()
        result = await original_search(db, **kwargs)
        searched.set()
        return result

    async def reverse_read(db, email_id, **kwargs):
        db_sessions.append(db)
        if email_id == 5:
            await read.wait()
        result = await original_read(db, email_id, **kwargs)
        read.set()
        return result

    searches = reply("search_mail", "search_mail")
    for call, n in zip(searches.choices[0].message.tool_calls, [5, 7]):
        call.function.arguments = json.dumps({"q": f"通知{n}"})

    class Reader(MockModelClient):
        async def chat(self, messages, **kwargs):
            if len(self.requests) == 1:
                reads = reply("read_mail", "read_mail")
                for call, message in zip(reads.choices[0].message.tool_calls, messages[-2:]):
                    item = json.loads(message["content"])["items"][0]
                    call.function.arguments = json.dumps({"ref": item["ref"]})
                self._responses.extend([reads, reply(text="已读")])
            return await super().chat(messages, **kwargs)

    client = Reader(searches)
    monkeypatch.setattr(settings, "OpenAIClient", lambda **kw: client)
    monkeypatch.setattr(search_mail, "list_emails", reverse_search)
    monkeypatch.setattr(read_mail, "get_email", reverse_read)
    run = ChatRun()
    async with asyncio.timeout(10):
        await ask_mail(sessions, [1], "查信", run=run)
    assert len(set(db_sessions)) == 4
    found = [json.loads(m["content"]) for m in client.requests[1]["messages"][-2:]]
    assert [r["items"][0]["cite"] for r in found] == [1, 2]
    assert len({r["search_ref"] for r in found}) == 2
    bodies = [json.loads(m["content"]) for m in client.requests[2]["messages"][-2:]]
    assert [(b["subject"], b["cite"]) for b in bodies] == [("通知5", 1), ("通知7", 2)]
    assert run.coverage["read"] == run.coverage["listed"] == 2
    activities = []
    while not run.queue.empty():
        event, data = run.queue.get_nowait()
        if event == "activity":
            activities.append(data)
    assert [item["kind"] for item in activities] == ["search", "search", "read", "read"]
    assert [item["subject"] for item in activities[2:]] == ["通知5", "通知7"]


async def test_revoke_while_searching_publishes_nothing(sessions, monkeypatch):
    from mailagent_desktop.assistant.tools import MailTools
    original = MailTools.execute
    ready = asyncio.Event()
    closed = asyncio.Event()

    async def revoke(self, call, **kwargs):
        if call.id == "c0":
            ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        result = await original(self, call, **kwargs)
        await ready.wait()
        async with sessions.begin() as db:
            await db.execute(delete(AIGrant))
        return result

    client = MockModelClient(reply("search_mail", "search_mail", "save_draft"))
    monkeypatch.setattr(settings, "OpenAIClient", lambda **kw: client)
    monkeypatch.setattr(MailTools, "execute", revoke)
    run = ChatRun()
    async with asyncio.timeout(10):
        with pytest.raises(PermissionError):
            await ask_mail(sessions, [1], "查信", run=run)
    assert closed.is_set() and len(client.requests) == 1 and not run.drafts
    while not run.queue.empty():
        assert run.queue.get_nowait()[0] != "activity"


async def test_tool_limit_applies_before_dispatch(monkeypatch):
    from mailagent_desktop.agent import loop

    monkeypatch.setattr(loop, "MAX_TOOLS", MAX_PARALLEL_READS + 1)
    client = MockModelClient(reply(*["search_mail"] * (MAX_PARALLEL_READS + 2), "save_draft"), reply(text="完成"))
    seen = []

    async def execute(call):
        seen.append(call.id)
        return ToolResult(call.id, {})

    answer = await Agent(client, SPECS, execute).run(MESSAGES)
    assert answer.tool_calls == loop.MAX_TOOLS
    assert set(seen) == {f"c{i}" for i in range(loop.MAX_TOOLS)}
    results = [m for m in client.requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [f"c{i}" for i in range(loop.MAX_TOOLS)]


async def test_recheck_before_publishing_waiting_result():
    from mailagent_desktop.agent.tools import PreparedRead

    published = []
    revoked = False

    async def check():
        if revoked:
            raise PermissionError

    def finish(call):
        nonlocal revoked
        published.append(call.id)
        revoked = True
        return ToolResult("ok", {})

    async def execute(call):
        return PreparedRead(lambda: finish(call))

    from mailagent_desktop.agent.hooks import HookRegistry
    client = MockModelClient(reply("search_mail", "read_mail", "save_draft"))
    agent = Agent(client, SPECS, execute, hooks=HookRegistry(check_access=check))
    with pytest.raises(PermissionError):
        await agent.run(MESSAGES)
    assert published == ["c0"] and agent.tool_count == 2 and len(client.requests) == 1
