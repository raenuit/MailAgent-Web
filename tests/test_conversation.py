import asyncio

import pytest
from sqlalchemy import delete, select, update

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.models import ChatTurn, ModelSettings
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import HISTORY, URL, ask_payload, create_conv, frames, mcp_env, reply  # noqa: F401

pytestmark = pytest.mark.anyio


async def test_multiturn_replay_and_restore_and_delete(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    factory.side_effect = [MockModelClient(reply("回答1")), MockModelClient(reply("回答2"))]

    first = ask_payload(key, "第一问")
    done1 = dict(frames(await client.post(URL, json=first)))["done"]
    replay = dict(frames(await client.post(URL, json=first)))["done"]
    assert replay["turn_id"] == done1["turn_id"] and replay["requests"] == 0

    done2 = dict(frames(await client.post(URL, json=ask_payload(key, "第二问", done1["turn_id"], 2))))["done"]
    assert done2["text"] == "回答2"

    rows = (await client.get(HISTORY)).json()
    assert [r["conversation_id"] for r in rows] == [key]
    page = (await client.get(f"{HISTORY}/{key}")).json()
    assert [t["question"] for t in page["turns"]] == ["第一问", "第二问"]
    assert page["history_budget"] == 65536

    assert (await client.delete(f"{HISTORY}/{key}")).status_code == 200
    assert (await client.get(f"{HISTORY}/{key}")).status_code == 404
    async with sessions() as db:
        assert not await db.scalar(select(ChatTurn))


@pytest.mark.parametrize("bad", ["stale", "endpoint", "cleared"])
async def test_block_invalid_followup_before_model(mcp_env, bad):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    factory.side_effect = [MockModelClient(reply("ok"))]
    tid = dict(frames(await client.post(URL, json=ask_payload(key, "首问"))))["done"]["turn_id"]
    data = ask_payload(key, "追问", tid, 2)
    if bad == "stale":
        data["follow"]["expected_last_turn_id"] = None
    elif bad == "endpoint":
        async with sessions.begin() as db:
            await db.execute(update(ModelSettings).values(base_url="https://new.example.test"))
    else:
        async with sessions.begin() as db:
            await db.execute(delete(ModelSettings))
    events = frames(await client.post(URL, json=data))
    assert events[-1][1]["code"] in {"permission", "history"}
    assert factory.call_count == 1


async def test_duplicate_and_cancel_do_not_save_partial_turn(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    started = asyncio.Event()

    class Wait(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    factory.side_effect = [Wait()]
    data = ask_payload(key, "问")
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(URL, json=data))
        await started.wait()
        assert (await client.post(URL, json=data)).status_code == 409
        state = client._transport.app.state
        await client.post(URL + "/cancel", json={"run_id": next(iter(state.running_agents))})
        assert frames(await task)[-1][1]["code"] == "cancelled"
        assert not state.busy_conversations
    async with sessions() as db:
        assert not await db.scalar(select(ChatTurn))


async def test_delete_stops_active_and_prevents_late_write(mcp_env):
    client, sessions, factory, _ = mcp_env
    key = await create_conv(client)
    started = asyncio.Event()

    class Waiting(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    waiting = Waiting()
    factory.side_effect = [MockModelClient(reply("ok")), waiting]
    tid = dict(frames(await client.post(URL, json=ask_payload(key, "面试"))))["done"]["turn_id"]
    data = ask_payload(key, "时间", tid, 2)
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(URL, json=data))
        await started.wait()
        assert (await client.delete(f"{HISTORY}/{key}")).status_code == 200
        assert waiting.closed and frames(await task)[-1][1]["code"] == "cancelled"
    assert frames(await client.post(URL, json=data))[-1][1]["code"] == "history"
    async with sessions() as db:
        assert not await db.scalar(select(ChatTurn))


async def test_page_old_history(mcp_env):
    client, _, factory, _ = mcp_env
    key = await create_conv(client)
    factory.side_effect = [MockModelClient(reply("r")) for _ in range(11)]
    tid = None
    for n in range(1, 12):
        tid = dict(frames(await client.post(URL, json=ask_payload(key, str(n), tid, n))))["done"]["turn_id"]
    page = (await client.get(f"{HISTORY}/{key}")).json()
    assert page["has_more"] and [t["question"] for t in page["turns"]] == [str(i) for i in range(2, 12)]
    old = (await client.get(f"{HISTORY}/{key}", params={"before": page["turns"][0]["id"]})).json()
    assert not old["has_more"] and [t["question"] for t in old["turns"]] == ["1"]


async def test_trim_keeps_recent_pairs(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 600)
    messages = [{"role": "system", "content": "规则"}, {"role": "user", "content": "旧问题"},
                {"role": "assistant", "content": "大" * 200}, {"role": "user", "content": "新问题"},
                {"role": "assistant", "content": "新回答"}, {"role": "user", "content": "追问"}]
    assert context.fit_context(messages, []) == [messages[0], context.NOTICE, *messages[-3:]]
