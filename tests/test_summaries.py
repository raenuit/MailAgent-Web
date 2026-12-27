import asyncio
import json

from openai.types.chat import ChatCompletionMessageFunctionToolCall
from openai.types.completion_usage import CompletionUsage
import pytest
from sqlalchemy import delete, func, select

from mailagent_desktop.agent.context import INPUT_BYTES, request_size
from mailagent_desktop.assistant import summaries
from mailagent_desktop.assistant.summaries import SUMMARY_LABEL, _message
from mailagent_desktop.assistant.models import AIGrant, ChatContextState, ChatTurn, ChatTurnSource
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.mock import MockModelClient
from test_chat import URL, frames
from test_conversation import HISTORY, ask, create
from test_summary import inbox, reply

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _compact_token_scale(monkeypatch):
    # 测试样本每轮约 7000 字节 (≈ 2333 Token)，等比例缩小测试阈值而不让生产阈值迁就样本。
    monkeypatch.setattr(summaries, "COMPACT_TRIGGER_TOKENS", 21_845)
    monkeypatch.setattr(summaries, "RECENT_TARGET_TOKENS", 13_653)


def response(digest=False):
    r = reply()
    if digest:
        r.choices[0].message.content = json.dumps(dict(goal="找面试", constraints=["限当日"],
                                                      progress=[], open_questions=[]), ensure_ascii=False)
    r.usage = CompletionUsage(prompt_tokens=200 if digest else 100, completion_tokens=10,
                              total_tokens=210 if digest else 110)
    return r


async def seed(sessions, key, start=1, count=10, length=7000):
    async with sessions.begin() as db:
        rows = [ChatTurn(conversation_id=key, question=f"问题{i}", answer="a"*length,
                         request_id=f"sample{i}") for i in range(start, start+count)]
        db.add_all(rows)
        await db.flush()
        if start == 1:
            db.add(ChatTurnSource(turn_id=rows[0].id, ordinal=1, account_id=1,
                                  email_id=1, uid_validity=5, uid=1))
        return [r.id for r in rows]


def query(key, ids, n=1):
    data = ask(key, "继续", ids[-1], n)
    data["follow"]["compact"] = True
    return data


async def test_anchor_compaction_and_search_history(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key, count=3)
    # 在锚点之前穿插另一会话，限定 CURRENT 检索时不能混入其他会话。
    other = await create(client)
    await seed(sessions, other, start=100, count=1)
    ids.extend(await seed(sessions, key, start=4, count=7))

    request = response()
    request.choices[0].message.tool_calls = [ChatCompletionMessageFunctionToolCall(
        id="lookup", type="function",
        function=dict(name="search_history", arguments='{"keyword":"问题","conversation_ref":"CURRENT","limit":3}'))]
    model = MockModelClient(response(True), request, response())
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
    assert "recall_history" not in {t["function"]["name"] for t in main_req["tools"]}
    async with sessions() as db:
        saved = await db.get(ChatContextState, key)
        assert saved.anchor_json is not None and saved.anchor_through_turn_id == ids[4]


async def test_history_tools_keep_static_list_when_compact_off_or_pinned(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key, count=10)
    call = response()
    call.choices[0].message.tool_calls = [ChatCompletionMessageFunctionToolCall(
        id="lookup", type="function",
        function=dict(name="search_history", arguments='{"keyword":"问题","conversation_ref":"CURRENT","limit":3}'))]
    off_model = MockModelClient(call, response())
    pin_model = MockModelClient(response(True), call, response())
    factory.side_effect = [off_model, pin_model]
    off_events = dict(frames(await client.post(URL, json=ask(key, "查旧问答", ids[-1], 1))))
    assert off_events["done"]["requests"] == 2
    off_names = {t["function"]["name"] for t in off_model.requests[0]["tools"]}
    assert {"list_conversations", "search_history", "read_history"}.issubset(off_names)
    assert "recall_history" not in off_names
    pinned = query(key, [off_events["done"]["turn_id"]], 2)
    pinned["follow"]["card"] = {"turn_id": ids[0], "ordinal": 1}
    pin_events = dict(frames(await client.post(URL, json=pinned)))
    assert pin_events["done"]["requests"] == 3
    assert pin_model.requests[1]["tools"] == off_model.requests[0]["tools"]


async def test_digest_reuse_increment_replay_disable_and_cascade(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key)
    first, second, third, off = [MockModelClient(*responses) for responses in (
        (response(True), response()), (response(),), (response(True), response()), (response(),))]
    factory.side_effect = [first, second, third, off]
    data = query(key, ids)
    data["follow"]["card"] = {"turn_id": ids[0], "ordinal": 1}
    events = dict(frames(await client.post(URL, json=data)))
    assert events["done"]["requests"] == 2
    assert events["usage"]["compression_calls"] == 1
    assert events["usage"]["totals"]["input"] == 300
    assert "已更新" in events["memory"]["message"]
    digest, main = first.requests
    # 缓存蹭写模式：system + 5 轮 * 2 条 + 首轮旧引用回填定位对 (assistant_tc + tool) + 末尾整理指令 = 14。
    assert digest["tools"] == main["tools"] and len(digest["messages"]) == 14
    assert digest["messages"][0] == main["messages"][0]
    assert summaries.TRAIL_MARKER in digest["messages"][-1]["content"]
    assert main["messages"][1]["name"] == "history_summary"
    assert main["messages"][1]["content"].startswith("【较早对话摘要】")
    assert SUMMARY_LABEL in main["messages"][1]["content"]
    assert main["messages"][-2]["name"] == "pinned_mail"
    # tools 保持会话级静态一致（含跨会话检索工具，不再包含已移除的 recall_history）。
    assert "search_history" in {spec["function"]["name"] for spec in main["tools"]}
    assert main["messages"][-2]["content"] not in main["messages"][0]["content"]
    assert main["messages"][2]["content"].endswith("问题6")
    assert dict(frames(await client.post(URL, json=data)))["done"]["requests"] == 0
    assert factory.call_count == 1
    async with sessions() as db:
        saved = await db.get(ChatContextState, key)
        assert saved.anchor_through_turn_id == ids[4] and saved.generation == 1
        assert json.loads(saved.anchor_json)["goal"] == "找面试"
        assert main["messages"][1]["content"] == SUMMARY_LABEL + saved.anchor_json
        assert _message(saved.anchor_json) == main["messages"][1]
        assert len((await db.get(ChatTurn, ids[0])).answer) == 7000
    events = dict(frames(await client.post(URL, json=query(key, [events["done"]["turn_id"]], 2))))
    assert events["done"]["requests"] == 1
    assert second.requests[0]["messages"][1] == main["messages"][1]
    more = await seed(sessions, key, start=11, count=5)
    events = dict(frames(await client.post(URL, json=query(key, more, 3))))
    assert events["done"]["requests"] == 2
    messages = third.requests[0]["messages"]
    assert messages[1] == main["messages"][1]
    assert messages[2]["content"].endswith("问题6")
    assert all(not (m.get("content") or "").endswith("] 问题1") for m in messages[2:-1])
    data = ask(key, "关闭", events["done"]["turn_id"], 4)
    assert "done" in dict(frames(await client.post(URL, json=data)))
    assert all(m.get("name") != "history_summary" for m in off.requests[0]["messages"])
    assert off.requests[0]["tools"] == main["tools"]
    assert off.requests[0]["messages"][0] == main["messages"][0]
    assert (await client.delete(HISTORY + "/" + key)).status_code == 200
    async with sessions() as db:
        assert await db.get(ChatContextState, key) is None


@pytest.mark.parametrize("failure", ["timeout", "invalid"])
async def test_fallback_without_advancing_cursor(inbox, failure):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key)
    model = MockModelClient(ModelError("timeout") if failure == "timeout" else reply(), response())
    factory.side_effect = [model]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert "未覆盖" in events["memory"]["message"] and events["done"]["requests"] == 2
    assert model.requests[1]["messages"][1]["content"].endswith("问题2")
    async with sessions() as db:
        assert (await db.get(ChatContextState, key)).anchor_json is None


async def test_catch_up_across_batches(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key, count=100)
    first = MockModelClient(response(True), response())
    second = MockModelClient(response(True), response())
    factory.side_effect = [first, second]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert "未覆盖" in events["memory"]["message"]
    assert request_size(first.requests[0]["messages"], []) <= INPUT_BYTES
    # 扣除系统指令、首轮旧引用回填的 2 条定位消息和末尾整理指令后计算轮次下标。
    end = len(first.requests[0]["messages"]) - 2
    assert 60 < end < 190
    expected_turn_idx = ((end - 2 + 1) // 2) - 1
    async with sessions() as db:
        assert (await db.get(ChatContextState, key)).anchor_through_turn_id == ids[expected_turn_idx]
    events = dict(frames(await client.post(URL, json=query(key, [events["done"]["turn_id"]], 2))))
    assert "未覆盖" in events["memory"]["message"]
    assert second.requests[0]["messages"][2]["content"].endswith(f"问题{expected_turn_idx + 2}")


@pytest.mark.parametrize("change", ["revoke", "conflict", "cancel"])
async def test_stop_before_main_request(inbox, change):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key)
    started = asyncio.Event()

    class Change(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            if change == "cancel":
                await asyncio.Event().wait()
            async with sessions.begin() as db:
                if change == "revoke":
                    await db.execute(delete(AIGrant))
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
    assert len(model.requests) <= 1
    async with sessions() as db:
        assert (await db.get(ChatContextState, key)).anchor_json is None
        assert await db.scalar(select(func.count()).select_from(ChatTurn)) == 10 + (change == "conflict")


async def test_restore_and_clear_summary_keeps_turns(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    ids = await seed(sessions, key)
    factory.side_effect = [MockModelClient(response(True), response())]
    assert "done" in dict(frames(await client.post(URL, json=query(key, ids))))
    path = HISTORY + "/" + key
    page = (await client.get(path)).json()
    assert page["has_summary"]
    assert (await client.delete(path + "/summary")).status_code == 200
    restored = (await client.get(path)).json()
    assert not restored["has_summary"] and restored["turns"] == page["turns"]
    assert factory.call_count == 1


async def test_summary_only_when_needed_and_reuse_after_answer_error(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    first = MockModelClient(response())
    fail = MockModelClient(response(True), ModelError("network"))
    retry = MockModelClient(response())
    factory.side_effect = [first, fail, retry]
    assert "done" in dict(frames(await client.post(URL, json=query(key, [None]))))
    assert len(first.requests) == 1
    ids = await seed(sessions, key)
    data = query(key, ids, 2)
    assert "error" in dict(frames(await client.post(URL, json=data)))
    assert "done" in dict(frames(await client.post(URL, json=data)))
    assert len(retry.requests) == 1 and retry.requests[0]["messages"][1]["name"] == "history_summary"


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
