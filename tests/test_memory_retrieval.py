import json

import pytest
from sqlalchemy import select

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.models import ChatTurn
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import ENDPOINT, MEM, PREF, URL, ask_payload, create_conv, enable_memory, frames, mcp_env, reply  # noqa: F401
from test_summaries import query, response, seed

pytestmark = pytest.mark.anyio


async def test_multi_only_no_history_pollution_and_replay(mcp_env):
    client, sessions, factory, _ = mcp_env
    await enable_memory(client)
    models = [MockModelClient(reply("ok")) for _ in range(5)]
    factory.side_effect = models
    key = await create_conv(client)
    data = ask_payload(key, "只看南京")
    events = dict(frames(await client.post(URL, json=data)))
    assert events["long_memory"]["count"] == 1 and events["done"]["requests"] == 1
    messages = models[0].requests[0]["messages"]
    assert messages[1]["name"] == "turn_context" and messages[1]["role"] == "user"
    assert messages[2]["name"] == "user_memory" and messages[2]["role"] == "user"
    assert PREF["content"] in messages[2]["content"] and "revision" not in messages[2]["content"]
    assert messages[-1]["content"].endswith("只看南京") and "当前用户明确要求优先" in messages[0]["content"]
    async with sessions() as db:
        assert await db.scalar(select(ChatTurn.question)) == "只看南京"
    replay = dict(frames(await client.post(URL, json=data)))
    assert replay["done"]["requests"] == 0 and "long_memory" not in replay
    skip = ask_payload(key, "继续", events["done"]["turn_id"], 2, ignore_memory=True)
    assert "long_memory" not in dict(frames(await client.post(URL, json=skip)))
    await client.post(URL, json={"question": "单次"})
    await client.post(URL, json=ask_payload(await create_conv(client), "换个会话"))
    await client.put(MEM + "/settings", json=dict(enabled=False, revision=2))
    await client.post(URL, json=ask_payload(await create_conv(client), "关闭后"))
    assert [PREF["content"] in str(m.requests[0]["messages"]) for m in models] == [
        True, False, False, True, False]


async def test_summary_isolated_and_order(mcp_env, monkeypatch):
    from mailagent_desktop.assistant import summaries
    monkeypatch.setattr(summaries, "COMPACT_TRIGGER_TOKENS", 21_845)
    monkeypatch.setattr(summaries, "RECENT_TARGET_TOKENS", 13_653)
    client, sessions, factory, _ = mcp_env
    await enable_memory(client)
    key = await create_conv(client)
    ids = await seed(sessions, key)

    class EditDuringSummary(MockModelClient):
        async def chat(self, *args, **kwargs):
            if not self.requests:
                changed = {**PREF, "content": "压缩期间的新偏好"}
                assert (await client.put(MEM + "/1?revision=1", json=changed)).is_success
            return await super().chat(*args, **kwargs)

    model = EditDuringSummary(response(True), response())
    factory.side_effect = [model]
    events = dict(frames(await client.post(URL, json=query(key, ids))))
    assert events["done"]["requests"] == 2
    summary, main = model.requests
    assert PREF["content"] not in str(summary)
    assert main["messages"][1].get("name") == "history_summary"
    mem_msgs = [m for m in main["messages"] if m.get("name") == "user_memory"]
    assert len(mem_msgs) == 1 and PREF["content"] in mem_msgs[0]["content"]
    assert "压缩期间的新偏好" not in str(main)
    assert main["messages"][-2]["name"] == "user_memory"
    assert main["messages"][-3]["name"] == "turn_context"
    assert main["messages"][-1]["content"].endswith("继续")


@pytest.mark.parametrize("action", ["keep", "disable", "delete", "edit", "add", "endpoint", "reopen"])
async def test_tool_loop_keeps_snapshot_but_rechecks_consent(mcp_env, action):
    client, _, factory, _ = mcp_env
    await enable_memory(client)
    changed = {**PREF, "content": "偏好杭州的岗位"}

    class MutatingModel(MockModelClient):
        async def chat(self, messages, **kwargs):
            if not self.requests:
                if action in ("disable", "reopen"):
                    assert (await client.put(MEM + "/settings", json=dict(enabled=False, revision=2))).is_success
                    if action == "reopen":
                        consent = dict(enabled=True, revision=3, confirmed_base_url=ENDPOINT)
                        assert (await client.put(MEM + "/settings", json=consent)).is_success
                elif action == "delete":
                    assert (await client.delete(MEM + "/1?revision=1")).is_success
                elif action == "edit":
                    assert (await client.put(MEM + "/1?revision=1", json=changed)).is_success
                elif action == "add":
                    assert (await client.post(MEM, json=changed)).is_success
                elif action == "endpoint":
                    url = "/api/assistant/settings"
                    old = (await client.get(url)).json()
                    new = {**old, "base_url": "http://localhost:8080/v1"}
                    assert (await client.put(url, json=new)).is_success
                return await super().chat(messages, **kwargs)
            return await super().chat(messages, **kwargs)

    first = MutatingModel(reply(None, ("describe_mcp_tool", {"name": "list_available_accounts"})), reply("完成"))
    following = MockModelClient(reply("ok"))
    factory.side_effect = [first, following]
    events = dict(frames(await client.post(URL, json=ask_payload(await create_conv(client), "查面试"))))
    if action in ("disable", "reopen", "endpoint"):
        code = "permission" if action == "endpoint" else "memory_changed"
        assert events["error"]["code"] == code
        return
    assert events["done"]["requests"] == 2
    mem = [m for m in first.requests[1]["messages"] if m.get("name") == "user_memory"]
    assert len(mem) == 1 and PREF["content"] in mem[0]["content"]
    await client.post(URL, json=ask_payload(await create_conv(client), "下一问"))
    memory = [m["content"] for m in following.requests[0]["messages"] if m.get("name") == "user_memory"]
    assert (PREF["content"] in str(memory)) == (action in ("keep", "add"))
    assert (changed["content"] in str(memory)) == (action in ("edit", "add"))


async def test_new_service_requires_confirmation(mcp_env):
    client, _, _, _ = mcp_env
    await enable_memory(client)
    url = "/api/assistant/settings"
    old = (await client.get(url)).json()
    changed = {**old, "base_url": "http://localhost:8080/v1"}
    assert (await client.put(url, json=changed)).status_code == 200
    state = (await client.get(MEM)).json()
    assert not state["settings"]["enabled"] and state["items"][0]["content"] == PREF["content"]
    stale = dict(enabled=True, confirmed_base_url=ENDPOINT, revision=state["settings"]["revision"])
    assert (await client.put(MEM + "/settings", json=stale)).status_code == 409


def test_fit_context_with_two_background_blocks(monkeypatch):
    system = dict(role="system", content="规则")
    memory = dict(role="user", name="user_memory", content="偏好")
    digest = dict(role="user", name="history_summary", content="摘要")
    question = dict(role="user", content="当前")
    messages = [system, memory, digest, dict(role="user", content="旧" * 100),
                dict(role="assistant", content="回答"), question]
    for retained in ([memory, digest], [memory], []):
        expected = [system, context.NOTICE, *retained, question]
        monkeypatch.setattr(context, "INPUT_BYTES", context.request_size(expected, []))
        assert context.fit_context(messages, []) == expected
