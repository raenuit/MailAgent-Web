from datetime import UTC, datetime, timedelta
import json

from openai.types.chat import ChatCompletionMessageFunctionToolCall
import pytest
from sqlalchemy import delete

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.history import HistoryScope
from mailagent_desktop.assistant.models import (
    AIGrant,
    ChatContextState,
    ChatConversation,
    ChatConversationAccount,
    ChatTurn,
    ModelSettings,
)
from mailagent_desktop.assistant.tools.history_index import ConversationIndex
from mailagent_desktop.llm.mock import MockModelClient
from test_chat import URL, frames
from test_conversation import ask, create
from test_summary import inbox, reply

pytestmark = pytest.mark.anyio


def _ts(days_ago: int) -> datetime:
    return (datetime.now(UTC) - timedelta(days=days_ago)).replace(tzinfo=None)


async def _add_conv(sessions, cid: str, title: str, *, accounts=(1,), url="https://api.example.test/v1",
                    turns=None, days_ago=1, anchor_goal=None, raw_anchor_json=None):
    stamp = _ts(days_ago)
    turn_list = turns if turns is not None else [(f"q{i}", f"a{i}") for i in range(1)]
    ids = []
    async with sessions.begin() as db:
        db.add(ChatConversation(
            id=cid, title=title, confirmed_base_url=url,
            created_at=stamp - timedelta(hours=1), updated_at=stamp,
        ))
        await db.flush()
        db.add_all(ChatConversationAccount(conversation_id=cid, account_id=a) for a in accounts)
        for i, (q, a) in enumerate(turn_list):
            row = ChatTurn(
                conversation_id=cid, request_id=f"{cid}-r{i}",
                question=q, answer=a, created_at=stamp,
            )
            db.add(row)
            await db.flush()
            ids.append(row.id)
        if anchor_goal is not None or raw_anchor_json is not None:
            payload = (
                raw_anchor_json
                if raw_anchor_json is not None
                else json.dumps({"goal": anchor_goal, "constraints": [], "progress": [], "open_questions": []})
            )
            db.add(ChatContextState(
                conversation_id=cid, generation=1, anchor_seq=1, anchor_through_turn_id=1,
                anchor_json=payload,
            ))
    return ids


async def _get_model_ctx(sessions):
    async with sessions() as db:
        row = await db.get(ModelSettings, 1)
        return row.base_url, row.revision


async def test_list_conversations_filters_goals_last_question_and_pagination(inbox):
    client, sessions, _ = inbox
    current = await create(client)
    base_url, revision = await _get_model_ctx(sessions)

    await _add_conv(
        sessions, "a" * 32, "报销查询 M0123456789abcdef", url=base_url, days_ago=1,
        turns=[("q0", "a0"), ("q1", "a1"), ("最后一问 P0123456789abcdef " + "尾" * 40, "a2")],
        anchor_goal="核对12月报销进度 S0123456789abcdef",
    )
    await _add_conv(
        sessions, "b" * 32, "面试整理", url=base_url, days_ago=5,
        turns=[("查面试", "两封"), ("改时间", "已改")],
    )
    await _add_conv(
        sessions, "c" * 32, "老会话 " + "长" * 100, url=base_url, days_ago=12,
        raw_anchor_json="{broken-json",
    )
    await _add_conv(sessions, "d" * 32, "空会话", url=base_url, days_ago=0, turns=[])
    await _add_conv(sessions, "e" * 32, "别的地址", url="https://other.example.test/v1", days_ago=0)
    await _add_conv(sessions, "f" * 32, "双邮箱会话", accounts=(1, 2), url=base_url, days_ago=0)

    scope = HistoryScope(frozenset({1}), revision)
    follow = type("Follow", (), {"conversation_id": current, "expected_last_turn_id": None})()
    index = ConversationIndex()

    page1 = await index.list_conversations(sessions, scope, follow, json.dumps({"limit": 2, "offset": 0}))
    data1 = json.loads(page1.content)
    assert data1["total"] == 3 and data1["has_more"] is True
    assert [c["ref"] for c in data1["conversations"]] == ["C1", "C2"]
    assert "a" * 32 not in page1.content and "b" * 32 not in page1.content
    for leaked in ("M0123456789abcdef", "S0123456789abcdef", "P0123456789abcdef"):
        assert leaked not in page1.content
    assert data1["conversations"][0]["title"] == "报销查询 [旧引用]"
    assert data1["conversations"][0]["goal"] == "核对12月报销进度 [旧引用]"
    assert data1["conversations"][0]["last_question"].startswith("最后一问 [旧引用]")
    assert len(data1["conversations"][0]["last_question"]) == 41  # 40 + "…"
    assert data1["conversations"][0]["turns"] == 3
    assert data1["conversations"][1]["goal"] is None
    assert data1["conversations"][1]["last_question"] == "改时间"

    page2 = await index.list_conversations(sessions, scope, follow, json.dumps({"limit": 2, "offset": 2}))
    data2 = json.loads(page2.content)
    assert data2["total"] == 3 and data2["has_more"] is False
    assert data2["conversations"][0]["ref"] == "C3"
    assert data2["conversations"][0]["goal"] is None
    assert len(data2["conversations"][0]["title"]) == 81
    assert index.resolve("C1") == "a" * 32

    recent_day = (datetime.now(UTC) - timedelta(days=3)).astimezone().date().isoformat()
    filtered = json.loads((await index.list_conversations(
        sessions, scope, follow, json.dumps({"date_from": recent_day})
    )).content)
    assert filtered["total"] == 1 and filtered["conversations"][0]["ref"] == "C1"

    with pytest.raises(ToolError):
        await index.list_conversations(
            sessions, scope, follow, json.dumps({"date_from": "2026-12-20", "date_to": "2026-12-10"})
        )

    async with sessions.begin() as db:
        await db.execute(delete(AIGrant).where(AIGrant.account_id == 1))
    with pytest.raises(PermissionError):
        await index.list_conversations(sessions, scope, follow, "{}")


async def test_search_and_read_history_cross_session_and_current(inbox):
    client, sessions, _ = inbox
    current = await create(client)
    base_url, revision = await _get_model_ctx(sessions)

    # 先插历史会话第 1 轮，再插当前会话，再插历史会话第 2 轮（验证每会话独立从 1 开始编号）。
    await _add_conv(
        sessions, "a" * 32, "报销和简历", url=base_url, days_ago=4, anchor_goal="查报销",
        turns=[("帮我查12月报销审批 M0123456789abcdef", "报销单已通过，金额 800 元。")],
    )
    async with sessions.begin() as db:
        cur1 = ChatTurn(conversation_id=current, request_id="cur-1",
                        question="测试 DeepSeek 配置", answer="已确认使用 deepseek-chat。")
        cur2 = ChatTurn(conversation_id=current, request_id="cur-2",
                        question="未提交的未来轮次报销", answer="不应被搜到")
        db.add_all([cur1, cur2])
        await db.flush()
        cur_cutoff = cur1.id
        # 往历史会话追加第 2 轮（未进 anchor_goal 的新话题“改简历”）。
        db.add(ChatTurn(conversation_id="a" * 32, request_id="a-r2",
                        question="顺便帮我改一下简历邮件的报销说明",
                        answer="已修改完成 " + "长" * 4500, created_at=_ts(2)))

    await _add_conv(sessions, "e" * 32, "别的地址报销", url="https://other.example.test/v1",
                    turns=[("报销", "不该出现")])
    await _add_conv(sessions, "f" * 32, "双邮箱报销", accounts=(1, 2), url=base_url,
                    turns=[("报销", "不该出现")])

    scope = HistoryScope(frozenset({1}), revision)
    follow = type("Follow", (), {"conversation_id": current, "expected_last_turn_id": cur_cutoff})()
    index = ConversationIndex()

    # 2 字中文关键词跨会话搜索，且能搜到未进 goal 的新轮次。
    found = json.loads((await index.search_history(
        sessions, scope, follow, json.dumps({"keyword": "报销"})
    )).content)
    assert found["total"] == 2 and found["has_more"] is False
    assert [m["turn"] for m in found["matches"]] == [2, 1]
    assert all(m["conversation_ref"] == "C1" and not m["is_current"] for m in found["matches"])
    assert "M0123456789abcdef" not in json.dumps(found, ensure_ascii=False)
    assert "不该出现" not in json.dumps(found, ensure_ascii=False)
    assert "未提交" not in json.dumps(found, ensure_ascii=False)

    # 英文大小写不敏感命中当前会话（CURRENT），且截断在 cur_cutoff。
    cur_found = json.loads((await index.search_history(
        sessions, scope, follow, json.dumps({"keyword": "deepseek"})
    )).content)
    assert cur_found["total"] == 1
    assert cur_found["matches"][0]["conversation_ref"] == "CURRENT"
    assert cur_found["matches"][0]["is_current"] is True
    assert cur_found["matches"][0]["turn"] == 1

    # 相同参数重复调用时返回温和去重提示，不拦不同参数。
    dup_res = await index.search_history(sessions, scope, follow, json.dumps({"keyword": "DEEPSEEK"}))
    assert "完全相同" in dup_res.content

    # 限定到指定 conversation_ref，并验证非法 ref 报错。
    scoped = json.loads((await index.search_history(
        sessions, scope, follow, json.dumps({"keyword": "报销", "conversation_ref": "CURRENT"})
    )).content)
    assert scoped["total"] == 0
    with pytest.raises(ToolError):
        await index.search_history(sessions, scope, follow, json.dumps({"keyword": "报销", "conversation_ref": "C99"}))

    # 读取 C1 完整窗口，验证截断标记、引用清洗和 CURRENT 读取。
    read_c1 = json.loads((await index.read_history(
        sessions, scope, follow, json.dumps({"conversation_ref": "C1", "start_turn": 1, "end_turn": 2})
    )).content)
    assert read_c1["total_turns"] == 2 and read_c1["has_more"] is False
    assert [t["turn"] for t in read_c1["turns"]] == [1, 2]
    assert "M0123456789abcdef" not in read_c1["turns"][0]["question"]
    assert read_c1["turns"][0]["answer"] == "报销单已通过，金额 800 元。"
    assert read_c1["turns"][1]["truncated"] is True

    read_cur = json.loads((await index.read_history(
        sessions, scope, follow, json.dumps({"conversation_ref": "CURRENT", "start_turn": 1})
    )).content)
    assert read_cur["total_turns"] == 1 and read_cur["turns"][0]["question"] == "测试 DeepSeek 配置"

    # 目标会话被删除后 read_history 拒绝读取。
    async with sessions.begin() as db:
        await db.execute(delete(ChatConversation).where(ChatConversation.id == "a" * 32))
    with pytest.raises(ToolError):
        await index.read_history(sessions, scope, follow, json.dumps({"conversation_ref": "C1", "start_turn": 1}))


async def test_l1_and_l2_chain_in_chat_loop(inbox):
    client, sessions, factory = inbox
    old_id = await create(client)
    factory.side_effect = [MockModelClient(reply())]
    old_done = dict(frames(await client.post(URL, json=ask(old_id, "查12月报销单", None, 1))))["done"]
    async with sessions.begin() as db:
        t = await db.get(ChatTurn, old_done["turn_id"])
        t.answer = "张经理已批准 12 月报销单 1200 元。"

    cur_id = await create(client)

    def tool_reply(call_id, name, args):
        r = reply()
        r.choices[0].finish_reason = "tool_calls"
        r.choices[0].message.content = None
        r.choices[0].message.tool_calls = [ChatCompletionMessageFunctionToolCall(
            id=call_id, type="function", function=dict(name=name, arguments=json.dumps(args)),
        )]
        return r

    final = reply()
    final.choices[0].message.content = "查到了，是 1200 元。"
    model = MockModelClient(
        tool_reply("t1", "list_conversations", {}),
        tool_reply("t2", "search_history", {"keyword": "报销"}),
        tool_reply("t3", "read_history", {"conversation_ref": "C1", "start_turn": 1}),
        final,
    )
    factory.side_effect = [model]

    payload = ask(cur_id, "上周报销批了多少钱", None, 2)
    payload["follow"]["compact"] = False
    events = dict(frames(await client.post(URL, json=payload)))
    assert events["done"]["text"] == "查到了，是 1200 元。"
    tool_names = {t["function"]["name"] for t in model.requests[0]["tools"]}
    assert {"list_conversations", "search_history", "read_history"}.issubset(tool_names)
    assert "search_history" in model.requests[0]["messages"][0]["content"]
    tool_msgs = [json.loads(m["content"]) for m in model.requests[3]["messages"] if m["role"] == "tool"]
    assert tool_msgs[0]["conversations"][0]["ref"] == "C1"
    assert tool_msgs[1]["matches"][0]["conversation_ref"] == "C1"
    assert "1200 元" in tool_msgs[2]["turns"][0]["answer"]
