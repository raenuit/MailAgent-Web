import asyncio
import json

import pytest

from mailagent_desktop.agent import context
from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.tools import ToolError, ToolResult
from mailagent_desktop.assistant.batch import BatchBudget, BatchLimitReached, MAX_BATCH_CONCURRENCY
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.web.app import create_app
from test_agent import MESSAGES, SPECS, reply

pytestmark = pytest.mark.anyio


async def allowed():
    await asyncio.sleep(0)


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
    # 模型跨轮复用了 c0。只保护第一次加载，且保留同批的第二个调用。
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
    # 同批加载与搜索时不可重复预留。
    assert context.tool_content_budget(messages, [], protected={id(search)}) == free


async def test_concurrent_tools_share_forty_requests_per_question():
    slots = asyncio.Semaphore(3)
    run = ChatRun(batch_slots=slots)
    dispatched = []

    async def send():
        dispatched.append(1)
        await asyncio.sleep(0)
        return "ok"

    async def analyze(count):
        return await asyncio.gather(*(
            run.batch_budget.request(send, check_access=allowed) for _ in range(count)
        ), return_exceptions=True)

    assert await analyze(5) == ["ok"] * 5
    groups = await asyncio.gather(analyze(20), analyze(22))
    assert len(dispatched) == run.batch_budget.used == 40
    assert run.batch_budget.remaining == 0
    assert sum(isinstance(r, BatchLimitReached) for group in groups for r in group) == 7
    other = ChatRun(batch_slots=slots)
    assert other.batch_budget.remaining == 40
    assert await other.batch_budget.request(send, check_access=allowed) == "ok"


async def test_service_slots_are_shared_by_conversations(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        runs = [ChatRun(batch_slots=app.state.batch_slots) for _ in range(5)]
        active = peak = 0

        async def send():
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.01)
            active -= 1

        await asyncio.gather(*(run.batch_budget.request(send, check_access=allowed) for run in runs))
        assert peak == MAX_BATCH_CONCURRENCY == 3
        assert all(run.batch_budget.used == 1 for run in runs)


async def test_cancel_before_and_after_dispatch():
    slots = asyncio.Semaphore(1)
    budget = BatchBudget(slots)
    started = asyncio.Event()

    async def send():
        started.set()
        await asyncio.Event().wait()

    active = asyncio.create_task(budget.request(send, check_access=allowed))
    await asyncio.wait_for(started.wait(), timeout=2)
    waiting = asyncio.create_task(budget.request(send, check_access=allowed))
    await asyncio.sleep(0)
    for task in (waiting, active):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert budget.used == 1 and not slots.locked()


async def test_revoke_and_failure_accounting():
    budget = BatchBudget(asyncio.Semaphore(1))
    access = True

    async def check():
        if not access:
            raise PermissionError

    async def revoke():
        nonlocal access
        access = False
        return "不可返回"

    async def fail():
        raise TimeoutError

    with pytest.raises(PermissionError):
        await budget.request(revoke, check_access=check)
    with pytest.raises(PermissionError):
        await budget.request(fail, check_access=check)
    assert budget.used == 1
    with pytest.raises(TimeoutError):
        await budget.request(fail, check_access=allowed)
    assert budget.used == 2


@pytest.mark.parametrize("width", [0, -1, 4, True])
async def test_reject_unsafe_batch_width(width):
    with pytest.raises(ValueError):
        ChatRun(batch_slots=asyncio.Semaphore(3), batch_concurrency=width)
