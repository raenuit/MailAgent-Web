import json

import pytest
from sqlalchemy import select

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.context_manager import ContextManager
from mailagent_desktop.assistant.history import HistoryScope
from mailagent_desktop.assistant.models import ChatContextItem, ChatContextState, ChatTurn
from mailagent_desktop.assistant.summaries import _context_groups, _plan_context_cut
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import HISTORY, MEM, PREF, URL, ask_payload, create_conv, enable_memory, frames, mcp_env, reply  # noqa: F401

pytestmark = pytest.mark.anyio


def test_clear_tools_sticky_exclude_parallel_and_token_trigger(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 500_000)
    monkeypatch.setattr(context, "CLEAR_MIN_TOKENS", 30)
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "tool_calls": [{"id": "s1", "function": {"name": "load_skill"}}]},
        {"role": "tool", "tool_call_id": "s1", "content": "【内置技能】" + "x" * 1000},
        {"role": "assistant", "tool_calls": [{"id": "d1", "function": {"name": "describe_mcp_tool"}}]},
        {"role": "tool", "tool_call_id": "d1", "content": '{"name":"list_emails_metadata","parameters":{"type":"object"}}' + " " * 600},
        {"role": "assistant", "tool_calls": [{"id": "r1", "function": {"name": "read_mail"}}]},
        {"role": "tool", "tool_call_id": "r1", "content": json.dumps({"cite": 1, "ref": "M1", "body": "a" * 500})},
        {"role": "assistant", "tool_calls": [{"id": "g1", "function": {"name": "call_mcp_tool"}}]},
        {"role": "tool", "tool_call_id": "g1", "content": "z" * 500},
        {"role": "assistant", "tool_calls": [{"id": f"p{k}", "function": {"name": "call_mcp_tool"}} for k in range(4)]},
        *[{"role": "tool", "tool_call_id": f"p{k}", "content": "b" * 200} for k in range(4)],
    ]
    assert context.clear_tools(msgs, 5000, set(), token_count=1000) is msgs
    assert context.clear_tools(msgs, 5000, set(), token_count=50_000, keep_batches=1) is msgs
    cleared = {}
    out = context.clear_tools(msgs, 5000, set(), token_count=80_000, keep_batches=1, cleared_out=cleared)
    assert out[3] == msgs[3]
    assert out[5] == msgs[5]
    assert "body" not in json.loads(out[7]["content"])
    assert json.loads(out[7]["content"])["ref"] == "M1"
    assert out[9]["content"] == context.CLEARED_GENERIC
    assert out[11:] == msgs[11:]
    assert set(cleared) == {7, 9}
    sticky = context.clear_tools(msgs, 100, set(), token_count=10, sticky_indices={7, 9})
    assert "body" not in json.loads(sticky[7]["content"])
    assert sticky[9]["content"] == context.CLEARED_GENERIC


def test_plan_context_cut_never_splits_tool_pairs_or_amnesia_loop():
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "call_mcp_tool"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 30000},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "call_mcp_tool"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "y" * 25000},
        {"role": "assistant", "tool_calls": [{"id": "c3", "function": {"name": "call_mcp_tool"}}]},
        {"role": "tool", "tool_call_id": "c3", "content": "z" * 25000},
    ]
    assert _plan_context_cut(msgs[5:], anchor_tokens=0, trigger_tokens=300) == (0, False)
    cut_idx, should = _plan_context_cut(msgs, anchor_tokens=0, trigger_tokens=20_000, recent_target_tokens=13_000)
    assert should and cut_idx > 0
    assert cut_idx in {s for s, _ in _context_groups(msgs)}
    assert cut_idx <= 5


async def test_static_prefix_invariant_and_draft_scrub(mcp_env):
    client, sessions, factory, _ = mcp_env
    await enable_memory(client)
    key = await create_conv(client)
    models = [MockModelClient(reply()) for _ in range(4)]
    factory.side_effect = models

    tid = dict(frames(await client.post(URL, json=ask_payload(key, "第一问"))))["done"]["turn_id"]
    tid = dict(frames(await client.post(URL, json=ask_payload(key, "第二问", tid, 2, ignore_memory=True))))["done"]["turn_id"]
    assert (await client.put(MEM + "/1?revision=1", json=dict(PREF, content="成都"))).status_code == 200
    tid = dict(frames(await client.post(URL, json=ask_payload(key, "第三问", tid, 3, compact=True))))["done"]["turn_id"]
    dict(frames(await client.post(URL, json=ask_payload(key, "第四问", tid, 4))))

    reqs = [m.requests[0] for m in models]
    assert all(r["messages"][0] == reqs[0]["messages"][0] for r in reqs)
    assert all(r["tools"] == reqs[0]["tools"] for r in reqs)
    async with sessions() as db:
        items = list(await db.scalars(select(ChatContextItem).where(ChatContextItem.conversation_id == key)))
        assert len(items) == 8

    scrubbed = context.scrub_draft_content("read_draft", json.dumps({"draft_ref": "D1", "body": "绝密正文"}, ensure_ascii=False))
    assert "绝密正文" not in scrubbed and "body" not in json.loads(scrubbed)


async def test_legacy_backfill_and_clear_summary_resets_anchor(mcp_env):
    client, sessions, _, _ = mcp_env
    key = await create_conv(client)
    async with sessions.begin() as db:
        t1 = ChatTurn(conversation_id=key, request_id="old1", question="老问题1", answer="老回答1")
        t2 = ChatTurn(conversation_id=key, request_id="old2", question="老问题2", answer="老回答2")
        db.add_all([t1, t2])
        await db.flush()

    scope = HistoryScope("r1")
    loaded = await ContextManager.load(sessions, scope, key, compact=True, expected_last_turn_id=t2.id)
    assert loaded.anchor_message is None
    assert loaded.messages[0]["content"].endswith("老问题1")

    async with sessions.begin() as db:
        state = await db.get(ChatContextState, key)
        state.anchor_seq = 1
        state.anchor_through_turn_id = t1.id
        state.anchor_json = json.dumps(dict(goal="旧目标", constraints=[], progress=[], open_questions=[]), ensure_ascii=False)

    assert (await client.delete(f"{HISTORY}/{key}/summary")).status_code == 200
    async with sessions() as db:
        state = await db.get(ChatContextState, key)
        assert state.anchor_seq == 0 and state.anchor_json is None and state.generation == 1
