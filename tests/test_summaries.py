import asyncio
import json

from openai.types.completion_usage import CompletionUsage
import pytest
from sqlalchemy import func, select, update

from mailagent_desktop.agent.context import INPUT_BYTES, request_size
from mailagent_desktop.assistant import summaries
from mailagent_desktop.assistant.models import ChatContextState, ChatTurn, ModelSettings
from mailagent_desktop.assistant.summaries import SUMMARY_LABEL, _message
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import HISTORY, URL, ask_payload, create_conv, frames, mcp_env, reply  # noqa: F401

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _compact_token_scale(monkeypatch):
    monkeypatch.setattr(summaries, "COMPACT_TRIGGER_TOKENS", 21_845)
    monkeypatch.setattr(summaries, "RECENT_TARGET_TOKENS", 13_653)


def response(digest=False):
    r = reply()
    if digest:
        r.choices[0].message.content = json.dumps(
            dict(goal="找面试", constraints=["限当日"], progress=[], open_questions=[]),
            ensure_ascii=False,
        )
    r.usage = CompletionUsage(prompt_tokens=200 if digest else 100, completion_tokens=10,
                              total_tokens=210 if digest else 110)
    return r


async def seed(sessions, key, start=1, count=10, length=7000):
    async with sessions.begin() as db:
        rows = [
            ChatTurn(conversation_id=key, question=f"问题{i}", answer="a" * length, request_id=f"sample{i}")
            for i in range(start, start + count)
        ]
        db.add_all(rows)
        await db.flush()
        return [r.id for r in rows]


def query(key, ids, n=1):
    return ask_payload(key, "继续", ids[-1], n, compact=True)


async def test_anchor_compaction_and_search_history(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key, count=3)
    other = await create_conv(client)
    await seed(sessions, other, start=100, count=1)
    ids.extend(await seed(sessions, key, start=4, count=7))

    model = MockModelClient(
        response(True),
        reply(None, ("search_history", {"keyword": "问题", "conversation_ref": "CURRENT", "limit": 3})),
        response(),
    )
    factory.side_effect = [model]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert events["done"]["requests"] == 3
    assert events["usage"]["compression_calls"] == 1
    digest_req, main_req, after_search = model.requests
    assert digest_req["tools"] == main_req["tools"]
    assert digest_req["messages"][0] == main_req["messages"][0]
    assert summaries.TRAIL_MARKER in digest_req["messages"][-1]["content"]
    assert main_req["messages"][1]["name"] == "history_summary"
    found = json.loads(after_search["messages"][-1]["content"])["matches"]
    assert [row["question"] for row in found] == ["问题10", "问题9", "问题8"]
    assert "问题100" not in str(found)
    async with sessions() as db:
        saved = await db.get(ChatContextState, key)
        assert saved.anchor_json is not None and saved.anchor_through_turn_id == ids[4]


async def test_digest_reuse_disable_and_cascade(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key)
    first, second, third, off = [MockModelClient(*responses) for responses in (
        (response(True), response()), (response(),), (response(True), response()), (response(),))]
    factory.side_effect = [first, second, third, off]
    data = query(key, ids)
    events = dict(frames(await client.post(URL, json=data)))
    assert events["done"]["requests"] == 2
    assert events["usage"]["compression_calls"] == 1
    assert "已更新" in events["memory"]["message"]
    digest, main = first.requests
    # system + 5 轮 * 2 条 + 末尾整理指令 = 12
    assert digest["tools"] == main["tools"] and len(digest["messages"]) == 12
    assert main["messages"][1]["name"] == "history_summary"
    assert SUMMARY_LABEL in main["messages"][1]["content"]
    assert dict(frames(await client.post(URL, json=data)))["done"]["requests"] == 0
    assert factory.call_count == 1
    async with sessions() as db:
        saved = await db.get(ChatContextState, key)
        assert saved.anchor_through_turn_id == ids[4] and saved.generation == 1
        assert _message(saved.anchor_json) == main["messages"][1]
    events = dict(frames(await client.post(URL, json=query(key, [events["done"]["turn_id"]], 2))))
    assert events["done"]["requests"] == 1
    more = await seed(sessions, key, start=11, count=5)
    events = dict(frames(await client.post(URL, json=query(key, more, 3))))
    assert events["done"]["requests"] == 2
    data = ask_payload(key, "关闭", events["done"]["turn_id"], 4, compact=False)
    assert "done" in dict(frames(await client.post(URL, json=data)))
    assert all(m.get("name") != "history_summary" for m in off.requests[0]["messages"])
    assert (await client.delete(f"{HISTORY}/{key}")).status_code == 200
    async with sessions() as db:
        assert await db.get(ChatContextState, key) is None


@pytest.mark.parametrize("failure", ["timeout", "invalid"])
async def test_fallback_without_advancing_cursor(mcp_env, failure):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key)
    model = MockModelClient(ModelError("timeout") if failure == "timeout" else reply(), response())
    factory.side_effect = [model]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert "未覆盖" in events["memory"]["message"] and events["done"]["requests"] == 2
    async with sessions() as db:
        assert (await db.get(ChatContextState, key)).anchor_json is None


async def test_catch_up_across_batches(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key, count=100)
    first = MockModelClient(response(True), response())
    factory.side_effect = [first]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert "未覆盖" in events["memory"]["message"]
    assert request_size(first.requests[0]["messages"], []) <= INPUT_BYTES


@pytest.mark.parametrize("change", ["revoke", "conflict", "cancel"])
async def test_stop_before_main_request(mcp_env, change):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key)
    started = asyncio.Event()

    class Change(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            if change == "cancel":
                await asyncio.Event().wait()
            async with sessions.begin() as db:
                if change == "revoke":
                    await db.execute(update(ModelSettings).values(revision="changed"))
                else:
                    db.add(ChatTurn(conversation_id=key, request_id="later", question="另一个问题", answer="回答"))
            return await super().chat(*args, **kwargs)

    model = Change(response(True))
    factory.side_effect = [model]
    async with asyncio.timeout(8):
        task = asyncio.create_task(client.post(URL, json=query(key, ids)))
        await started.wait()
        if change == "cancel":
            run_id = next(iter(client._transport.app.state.running_agents))
            await client.post(URL + "/cancel", json={"run_id": run_id})
        events = dict(frames(await task))
    assert events["error"]["code"] == dict(revoke="permission", conflict="history", cancel="cancelled")[change]
    async with sessions() as db:
        assert (await db.get(ChatContextState, key)).anchor_json is None
        assert await db.scalar(select(func.count()).select_from(ChatTurn)) == 10 + (change == "conflict")


async def test_restore_and_clear_summary_keeps_turns(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    ids = await seed(sessions, key)
    factory.side_effect = [MockModelClient(response(True), response())]
    assert "done" in dict(frames(await client.post(URL, json=query(key, ids))))
    path = f"{HISTORY}/{key}"
    page = (await client.get(path)).json()
    assert page["has_summary"]
    assert (await client.delete(path + "/summary")).status_code == 200
    restored = (await client.get(path)).json()
    assert not restored["has_summary"] and restored["turns"] == page["turns"]


async def test_summary_is_droppable_and_kept_separate_from_turns(monkeypatch):
    from mailagent_desktop.agent import context

    digest = dict(role="user", name="history_summary", content="摘要")
    system = dict(role="system", content="规则")
    question = dict(role="user", content="问")
    messages = [system, digest, question, dict(role="assistant", content="大" * 500), question]
    monkeypatch.setattr(context, "INPUT_BYTES", 400)
    assert context.fit_context(messages, []) == [system, context.NOTICE, digest, question]
    digest["content"] = "大" * 500
    assert context.fit_context(messages, []) == [system, context.NOTICE, question]
