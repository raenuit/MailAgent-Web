import json
from datetime import date
from contextlib import closing
import sqlite3

from alembic import command
import pytest
from sqlalchemy import delete, func, select, update

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.context_manager import ContextManager
from mailagent_desktop.assistant.models import (
    ChatContextItem,
    ChatContextSource,
    ChatContextState,
    ChatTurn,
    ChatTurnSource,
)
from mailagent_desktop.assistant.summaries import _context_groups, _plan_context_cut
from mailagent_desktop.assistant.tools import mail_tools
from mailagent_desktop.emails.models import Email, EmailBody
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.storage.database import migration_config, upgrade_database
from test_chat import URL, frames, sdk, stream, tool
from test_conversation import HISTORY, ask, create
from test_memory_retrieval import MEM, PREF, enable
from test_summary import BODY, inbox, reply

pytestmark = pytest.mark.anyio


def test_migration_upgrade_and_downgrade(tmp_path):
    path = tmp_path / "ctx.sqlite3"
    config = migration_config(path)
    command.upgrade(config, "a3f1c2d47b90")
    upgrade_database(path)
    with closing(sqlite3.connect(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"chat_context_state", "chat_context_items", "chat_context_sources"} <= tables
    command.downgrade(config, "a3f1c2d47b90")
    with closing(sqlite3.connect(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not ({"chat_context_state", "chat_context_items", "chat_context_sources"} & tables)


def test_clear_tools_sticky_exclude_parallel_and_token_trigger(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 500_000)
    monkeypatch.setattr(context, "CLEAR_MIN_TOKENS", 30)
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        # batch 0: load_skill (exempt!)
        {"role": "assistant", "tool_calls": [{"id": "s1", "function": {"name": "load_skill"}}]},
        {"role": "tool", "tool_call_id": "s1", "content": "【内置技能】" + "x" * 1000},
        # batch 1: read_mail (eligible!)
        {"role": "assistant", "tool_calls": [{"id": "r1", "function": {"name": "read_mail"}}]},
        {"role": "tool", "tool_call_id": "r1", "content": json.dumps({"cite": 1, "ref": "M1", "body": "a" * 500})},
        # batch 2: generic tool
        {"role": "assistant", "tool_calls": [{"id": "g1", "function": {"name": "custom_tool"}}]},
        {"role": "tool", "tool_call_id": "g1", "content": "z" * 500},
        # batch 3: final parallel batch with 4 calls (all must be protected!)
        {"role": "assistant", "tool_calls": [{"id": f"p{k}", "function": {"name": "read_mail"}} for k in range(4)]},
        *[{"role": "tool", "tool_call_id": f"p{k}", "content": json.dumps({"cite": k + 2, "ref": f"M{k+2}", "body": "b" * 200})} for k in range(4)],
    ]
    # 低于字节和 token 触发线：不清。
    assert context.clear_tools(msgs, 5000, set(), token_count=1000) is msgs
    # 字节低但真实 token 触发线达标：触发清理。
    cleared = {}
    out = context.clear_tools(msgs, 5000, set(), token_count=50_000, keep_batches=1, cleared_out=cleared)
    assert out[3] == msgs[3]  # load_skill 豁免
    assert "body" not in json.loads(out[5]["content"])
    assert json.loads(out[5]["content"])["ref"] == "M1"
    assert out[7]["content"] == context.CLEARED_GENERIC
    assert out[9:] == msgs[9:]  # 末条 4 个并行返回全保留
    assert set(cleared) == {5, 7}
    # 粘性重放：把原始未清理 msgs 连同 sticky_indices 再次传入且水位极低，仍必须重放占位。
    sticky = context.clear_tools(msgs, 100, set(), token_count=10, sticky_indices={5, 7})
    assert "body" not in json.loads(sticky[5]["content"])
    assert sticky[7]["content"] == context.CLEARED_GENERIC


def test_plan_context_cut_never_splits_tool_pairs_or_amnesia_loop():
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "read_mail"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 30000},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "read_mail"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "y" * 25000},
        {"role": "assistant", "tool_calls": [{"id": "c3", "function": {"name": "read_mail"}}]},
        {"role": "tool", "tool_call_id": "c3", "content": "z" * 25000},
    ]
    # 单个工作集（仅 2 个原子组）不触发压缩，防止失忆死循环。
    tiny = msgs[5:]
    assert _plan_context_cut(tiny, anchor_tokens=0, trigger_tokens=300) == (0, False)
    # 多组超限：cut_idx 必须落在原子组边界。
    cut_idx, should = _plan_context_cut(msgs, anchor_tokens=0, trigger_tokens=20_000, recent_target_tokens=13_000)
    assert should and cut_idx > 0
    group_starts = {s for s, _ in _context_groups(msgs)}
    assert cut_idx in group_starts
    # 切点后的最后 2 个工具批次必须完整保留。
    assert cut_idx <= 5


async def test_static_prefix_invariant_across_day_memory_draft_pin_and_compact(inbox, monkeypatch):
    from mailagent_desktop.assistant import tools as tools_mod

    client, sessions, factory = inbox
    await enable(client)
    key = await create(client)
    models = [MockModelClient(reply()) for _ in range(5)]
    factory.side_effect = models

    # Turn 1: 普通提问，无摘要，有长期记忆。
    d1 = ask(key, "第一问")
    tid = dict(frames(await client.post(URL, json=d1)))["done"]["turn_id"]

    # Turn 2: 跨天 + 关闭长期记忆。
    class NextDay:
        @classmethod
        def today(cls):
            return date(2026, 12, 27)
    monkeypatch.setattr(tools_mod, "date", NextDay)
    d2 = ask(key, "第二问", tid, 2)
    d2["follow"]["ignore_memory"] = True
    tid = dict(frames(await client.post(URL, json=d2)))["done"]["turn_id"]

    # Turn 3: 修改记忆 + 开启自动摘要。
    assert (await client.put(MEM + "/1?revision=1", json=dict(PREF, content="成都"))).status_code == 200
    d3 = ask(key, "第三问", tid, 3)
    d3["follow"]["compact"] = True
    tid = dict(frames(await client.post(URL, json=d3)))["done"]["turn_id"]

    # Turn 4: 建一封草稿后继续问。
    from openai.types.chat import ChatCompletionMessageFunctionToolCall
    reply_obj = reply()
    reply_obj.choices[0].message.tool_calls = [ChatCompletionMessageFunctionToolCall(
        id="draft_call_1", type="function",
        function=dict(name="save_draft", arguments=json.dumps({"subject": "测试", "body": "敏感草稿正文", "version": 0})),
    )]
    reply_obj.choices[0].finish_reason = "tool_calls"
    draft_model = MockModelClient(reply_obj, reply())
    factory.side_effect = [draft_model, models[3]]
    d4 = ask(key, "写草稿", tid, 4)
    tid = dict(frames(await client.post(URL, json=d4)))["done"]["turn_id"]

    # Turn 5: 确认草稿正文被擦除，且全部 5 轮 system & tools 字节级一致。
    d5 = ask(key, "总结一下", tid, 5)
    dict(frames(await client.post(URL, json=d5)))
    reqs = [models[0].requests[0], models[1].requests[0], models[2].requests[0],
            draft_model.requests[0], models[3].requests[0]]
    sys0 = reqs[0]["messages"][0]
    tools0 = reqs[0]["tools"]
    assert all(r["messages"][0] == sys0 for r in reqs)
    assert all(r["tools"] == tools0 for r in reqs)
    assert "2026-12-26" not in sys0["content"] and "2026-12-27" not in sys0["content"]
    # 验证跨天提问保留各自发送日期标签，且前端 ChatTurn.question 保持干净无前缀。
    assert reqs[0]["messages"][-1]["content"].startswith("[") and reqs[0]["messages"][-1]["content"].endswith("] 第一问")
    assert reqs[1]["messages"][1]["content"] == reqs[0]["messages"][-1]["content"]
    assert reqs[1]["messages"][-1]["content"] == "[2026-12-27] 第二问"
    async with sessions() as db:
        first_turn = await db.scalar(select(ChatTurn).where(ChatTurn.conversation_id == key).order_by(ChatTurn.id).limit(1))
        assert first_turn.question == "第一问"
    # 验证 Turn 4 的 save_draft 正文已从 DB 擦除，且未泄漏到 Turn 5。
    assert "敏感草稿正文" not in json.dumps(reqs[4]["messages"], ensure_ascii=False)
    async with sessions() as db:
        rows = list(await db.scalars(
            select(ChatContextItem).where(ChatContextItem.conversation_id == key, ChatContextItem.tool_name == "save_draft")
        ))
        assert len(rows) == 1
        assert "敏感草稿正文" not in rows[0].payload_json
    # 验证 read_draft 正文同样会被即时擦除并标记 is_cleared=True。
    scrubbed = context.scrub_draft_content("read_draft", json.dumps({"draft_ref": "D1", "body": "绝密正文"}, ensure_ascii=False))
    assert "绝密正文" not in scrubbed and "body" not in json.loads(scrubbed)
    assert "context_notice" in json.loads(scrubbed)


async def test_session_cite_reuse_direct_cite_and_revocation_scrub(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    seen = {}

    def first_turn(request):
        data = json.loads(request.content)
        last = data["messages"][-1]
        if last["role"] == "user":
            return tool("search_mail", '{"q":"面试","limit":1}')
        payload = json.loads(last["content"])
        if "items" in payload:
            item = payload["items"][0]
            seen["ref1"] = item["ref"]
            seen["cite1"] = item["cite"]
            return tool("read_mail", json.dumps({"ref": item["ref"]}))
        return stream((dict(content=f"已读[[{seen['cite1']}]]"), "stop"))

    # Turn 2 不重新 read_mail，直接复用会话内未清理的 [[cite1]]！
    def second_turn(request):
        messages = json.loads(request.content)["messages"]
        assert any(m["role"] == "tool" and "ref" in m["content"] for m in messages)
        return stream((dict(content=f"沿用引用[[{seen['cite1']}]]"), "stop"))

    factory.side_effect = [sdk(first_turn), sdk(second_turn)]
    t1 = dict(frames(await client.post(URL, json=ask(key, "查面试"))))["done"]
    assert t1["cards"] and seen["cite1"] == 1
    t2 = dict(frames(await client.post(URL, json=ask(key, "刚才那封呢", t1["turn_id"], 2))))["done"]
    assert t2["cards"] and t2["cards"][0]["id"] == t1["cards"][0]["id"]

    # Turn 3 搜索另一批邮件时，新增邮件 cite 递增而不重置，且原邮件 cite 不变。
    async with sessions.begin() as db:
        mail = await db.get(Email, t1["cards"][0]["id"])
        seen["email_id"] = mail.id

    def third_turn(request):
        data = json.loads(request.content)
        last = data["messages"][-1]
        if last["role"] == "user":
            return tool("search_mail", '{"q":"通知","limit":5}')
        items = json.loads(last["content"])["items"]
        seen["new_cites"] = [i["cite"] for i in items if i["ref"] != seen["ref1"]]
        seen["reused"] = [i["cite"] for i in items if i["ref"] == seen["ref1"]]
        return stream((dict(content="好的"), "stop"))

    factory.side_effect = [sdk(third_turn)]
    t3 = dict(frames(await client.post(URL, json=ask(key, "搜通知", t2["turn_id"], 3))))["done"]
    assert all(c > seen["cite1"] for c in seen["new_cites"])
    if seen["reused"]:
        assert seen["reused"] == [seen["cite1"]]

    # 删除该邮件后加载上下文，相关 tool 消息必须被物理擦除为 CLEARED_REVOKED。
    async with sessions.begin() as db:
        await db.execute(delete(Email).where(Email.id == seen["email_id"]))
    async with mail_tools(sessions, [1]) as scope:
        loaded = await ContextManager.load(
            sessions, scope, key, compact=True, expected_last_turn_id=t3["turn_id"],
        )
        assert not any(s.email_id == seen["email_id"] for _, s in loaded.active_sources)
        revoked_msgs = [m for m in loaded.messages if m.get("role") == "tool" and m.get("content") == context.CLEARED_REVOKED]
        assert revoked_msgs
    async with sessions() as db:
        cleared_rows = list(await db.scalars(
            select(ChatContextItem).where(ChatContextItem.conversation_id == key, ChatContextItem.is_cleared.is_(True))
        ))
        assert any(context.CLEARED_REVOKED in r.payload_json for r in cleared_rows)


async def test_legacy_backfill_and_clear_summary_resets_anchor(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    async with sessions.begin() as db:
        t1 = ChatTurn(conversation_id=key, request_id="old1", question="老问题1", answer="老回答1")
        t2 = ChatTurn(conversation_id=key, request_id="old2", question="老问题2", answer="老回答2")
        db.add_all([t1, t2])
        await db.flush()
        db.add(ChatTurnSource(turn_id=t1.id, ordinal=1, account_id=1, email_id=1, uid_validity=5, uid=1))

    async with mail_tools(sessions, [1]) as scope:
        loaded = await ContextManager.load(sessions, scope, key, compact=True, expected_last_turn_id=t2.id)
        assert loaded.anchor_message is None
        assert loaded.messages[0]["content"].endswith("老问题1")
        assert loaded.next_cite == 2

    # 写入新表锚点后，清除摘要会重置 ChatContextState 的锚点。
    async with sessions.begin() as db:
        state = await db.get(ChatContextState, key)
        state.anchor_seq = 1
        state.anchor_through_turn_id = t1.id
        state.anchor_json = json.dumps(dict(goal="旧目标", constraints=[], progress=[], open_questions=[]), ensure_ascii=False)

    assert (await client.delete(f"{HISTORY}/{key}/summary")).status_code == 200
    async with sessions() as db:
        state = await db.get(ChatContextState, key)
        assert state.anchor_seq == 0 and state.anchor_json is None and state.generation == 1
        assert await db.scalar(select(func.count()).select_from(ChatContextSource).where(ChatContextSource.conversation_id == key)) == 1
