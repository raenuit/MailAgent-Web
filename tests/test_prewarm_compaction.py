import asyncio
import json

from openai.types.completion_usage import CompletionUsage
import pytest
from sqlalchemy import delete

from mailagent_desktop.assistant import summaries
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.context_manager import ContextManager
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope
from mailagent_desktop.assistant.models import AIGrant, ChatContextState, ChatTurn
from mailagent_desktop.assistant.tools import mail_tools
from mailagent_desktop.llm.mock import MockModelClient
from test_conversation import create
from test_summary import inbox, reply

pytestmark = pytest.mark.anyio


def _digest(goal="找面试", constraints=None):
    r = reply()
    r.choices[0].message.content = json.dumps(
        dict(goal=goal, constraints=constraints or [], progress=[], open_questions=[]),
        ensure_ascii=False,
    )
    r.usage = CompletionUsage(prompt_tokens=200, completion_tokens=20, total_tokens=220)
    return r


async def _seed_long(sessions, conv_id, count=10, length=6000):
    async with sessions.begin() as db:
        rows = [
            ChatTurn(conversation_id=conv_id, question=f"问题{i}", answer="a" * length, request_id=f"pw-{i}")
            for i in range(1, count + 1)
        ]
        db.add_all(rows)
        await db.flush()
        return [r.id for r in rows]


@pytest.fixture
def _scaled_thresholds(monkeypatch):
    # 测试样本每轮约 2000 Token（6000 字节），按比例缩小水位线。
    monkeypatch.setattr(summaries, "PREWARM_TRIGGER_TOKENS", 14_000)
    monkeypatch.setattr(summaries, "PREWARM_STEP_TOKENS", 4_000)
    monkeypatch.setattr(summaries, "COMPACT_TRIGGER_TOKENS", 20_000)
    monkeypatch.setattr(summaries, "RECENT_TARGET_TOKENS", 8_000)


async def test_prewarm_single_flight_step_and_instant_swap(inbox, _scaled_thresholds):
    client, sessions, factory = inbox
    conv_id = await create(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    access = HistoryScope(frozenset({1}), "test-rev")
    async with sessions() as db:
        from mailagent_desktop.assistant.models import ModelSettings
        ms = await db.get(ModelSettings, 1)
        access = HistoryScope(frozenset({1}), ms.revision)

    # 先回填 ChatContextItem / ChatContextState。
    async with mail_tools(sessions, [1]) as scope:
        access = HistoryScope(scope.account_ids, scope.revision)
        await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])

    # 低于 14K 预热线时不触发。
    assert summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=10_000) is None

    # 阻塞首次后台任务以验证 Single-Flight 忙跳过。
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingMock(MockModelClient):
        async def chat(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().chat(*args, **kwargs)

    first_model = BlockingMock(_digest("预热摘要S1", ["约束1"]))
    factory.side_effect = [first_model]
    task1 = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=15_000)
    assert task1 is not None
    await entered.wait()
    # 槽位占用时再次触发必须直接跳过。
    assert summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=19_000) is None
    release.set()
    assert await summaries.wait_prewarm(sessions, conv_id) == "stored"
    assert await task1 == "stored"

    async with sessions() as db:
        st = await db.get(ChatContextState, conv_id)
        assert st.staged_anchor_json is not None
        assert json.loads(st.staged_anchor_json)["goal"] == "预热摘要S1"
        assert st.staged_through_seq is not None and st.staged_base_tokens == 15_000
        assert st.generation == 0 and st.anchor_json is None

    # 增量不足 PREWARM_STEP_TOKENS (4K) 时跳过更新。
    small_step_task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=17_000)
    assert small_step_task is not None
    assert await small_step_task == "step_not_reached"
    assert factory.call_count == 1

    # 达到 20K 触发 compact_context 时直接秒换热备摘要，零 LLM 调用。
    async with sessions.begin() as db:
        st = await db.get(ChatContextState, conv_id)
        st.last_prompt_tokens = 21_000
    run = ChatRun()
    unused_model = MockModelClient()
    async with mail_tools(sessions, [1]) as scope:
        loaded = await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
        follow = FollowUp(conversation_id=conv_id, request_id="a" * 32, expected_last_turn_id=ids[-1], compact=True)
        updated = await summaries.compact_context(sessions, access, follow, loaded, scope, unused_model, run)

    assert unused_model.requests == []
    assert run.compression_calls == 0
    assert updated.generation == 1
    assert updated.anchor_message is not None and "预热摘要S1" in updated.anchor_message["content"]
    assert updated.last_prompt_tokens is None
    events = []
    while not run.queue.empty():
        events.append(run.queue.get_nowait())
    assert any(name == "memory" and "预热" in payload.get("message", "") for name, payload in events)
    async with sessions() as db:
        st = await db.get(ChatContextState, conv_id)
        assert st.anchor_json is not None and st.generation == 1
        assert st.staged_anchor_json is None and st.staged_through_seq is None
        assert st.staged_through_turn_id is None and st.staged_base_tokens is None


def test_delta_three_branch_state_machine():
    st = ChatContextState(conversation_id="c" * 32, generation=0, anchor_seq=10, last_prompt_tokens=18_000)

    # Δ = 0：正常覆盖热备并更新基准。
    res0 = summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=20, boundary_turn_id=5,
        digest_json='{"goal":"S1","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=18_000,
    )
    assert res0 == "stored"
    assert st.staged_through_seq == 20 and st.staged_base_tokens == 18_000

    # 模拟前台用旧 S1 换血 1 次（gen -> 1，anchor_seq -> 16，重置低水位 last_prompt_tokens = None）。
    st.generation = 1
    st.anchor_seq = 16
    st.last_prompt_tokens = None
    summaries._clear_staged_fields(st)

    # Δ = 1：并发变基保留更新的 S2（seq 24 > 16），且绝不把 pre-swap 18000 写回 staged_base_tokens。
    res1 = summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=24, boundary_turn_id=7,
        digest_json='{"goal":"S2","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=18_000,
    )
    assert res1 == "rebased"
    assert st.staged_through_seq == 24
    assert json.loads(st.staged_anchor_json)["goal"] == "S2"
    assert st.staged_base_tokens == 0

    # Δ ≥ 2：跨代/同步降级双 +1 后，整份丢弃。
    st.generation = 2
    res2 = summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=30, boundary_turn_id=9,
        digest_json='{"goal":"OLD","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=22_000,
    )
    assert res2 == "discarded"
    assert json.loads(st.staged_anchor_json)["goal"] == "S2"


async def test_timeout_fallback_double_bump_blocks_late_task(inbox, _scaled_thresholds, monkeypatch):
    client, sessions, factory = inbox
    monkeypatch.setattr(summaries, "PREWARM_WAIT_SECONDS", 0.05)
    conv_id = await create(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    async with mail_tools(sessions, [1]) as scope:
        access = HistoryScope(scope.account_ids, scope.revision)
        await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
    async with sessions.begin() as db:
        st = await db.get(ChatContextState, conv_id)
        st.last_prompt_tokens = 21_000

    entered = asyncio.Event()
    release = asyncio.Event()

    class HungMock(MockModelClient):
        async def chat(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().chat(*args, **kwargs)

    factory.side_effect = [HungMock(_digest("迟到旧摘要"))]
    bg_task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=21_000)
    assert bg_task is not None
    await entered.wait()

    # 前台撞 20K，限时等待 0.05s 超时后走同步兜底（双 +1 -> generation == 2）。
    sync_model = MockModelClient(_digest("同步兜底摘要"))
    run = ChatRun()
    async with mail_tools(sessions, [1]) as scope:
        loaded = await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
        follow = FollowUp(conversation_id=conv_id, request_id="b" * 32, expected_last_turn_id=ids[-1], compact=True)
        updated = await summaries.compact_context(sessions, access, follow, loaded, scope, sync_model, run)

    assert updated.generation == 2
    assert "同步兜底摘要" in updated.anchor_message["content"]
    assert run.compression_calls == 1

    # 迟到旧任务苏醒时 Δ = 2 - 0 = 2，必须整份丢弃。
    release.set()
    assert await bg_task == "discarded"
    async with sessions() as db:
        st = await db.get(ChatContextState, conv_id)
        assert json.loads(st.anchor_json)["goal"] == "同步兜底摘要"
        assert st.staged_anchor_json is None


async def test_prewarm_discards_on_grant_revocation(inbox, _scaled_thresholds):
    client, sessions, factory = inbox
    conv_id = await create(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    async with mail_tools(sessions, [1]) as scope:
        access = HistoryScope(scope.account_ids, scope.revision)
        await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])

    class RevokeDuringChat(MockModelClient):
        async def chat(self, *args, **kwargs):
            async with sessions.begin() as db:
                await db.execute(delete(AIGrant))
            return await super().chat(*args, **kwargs)

    factory.side_effect = [RevokeDuringChat(_digest("撤权前摘要"))]
    task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=16_000)
    assert task is not None
    assert await task == "revoked"
    async with sessions() as db:
        st = await db.get(ChatContextState, conv_id)
        assert st.staged_anchor_json is None and st.anchor_json is None


def test_auto_10x_switches_between_cache_ride_and_delta():
    sys_prompt = "FIXED_SYSTEM"
    tools = [{"type": "function", "function": {"name": "search_mail", "parameters": {}}}]
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
    ]
    seqs = [1, 2, 3, 4]
    staged = {"role": "user", "name": "history_summary", "content": "【较早对话摘要】S1"}

    # 总前缀 < 10×6K=60K：全前缀蹭缓存，复用 system + tools + 原始消息，末尾追加指令。
    req, req_tools, stop, gap, mode = summaries._pack_cache_ride_request(
        messages, None, 4, static_system=sys_prompt, tools=tools,
        total_tokens=40_000, item_seqs=seqs, staged_anchor_msg=staged, staged_through_seq=2,
    )
    assert mode == "cache_ride" and not gap and stop == 4
    assert req_tools == tools
    assert req[0] == {"role": "system", "content": sys_prompt}
    assert req[1:5] == messages
    assert summaries.TRAIL_MARKER in req[-1]["content"]

    # 总前缀 ≥ 60K 且存在热备摘要：切纯增量模式，只带 S1 + seq>2 的新消息。
    req2, req2_tools, stop2, gap2, mode2 = summaries._pack_cache_ride_request(
        messages, None, 4, static_system=sys_prompt, tools=tools,
        total_tokens=65_000, item_seqs=seqs, staged_anchor_msg=staged, staged_through_seq=2,
    )
    assert mode2 == "delta" and not gap2 and stop2 == 4
    assert req2_tools == tools
    assert req2[0] == {"role": "system", "content": sys_prompt}
    assert req2[1] == staged
    assert req2[2:4] == messages[2:4]
    assert summaries.TRAIL_MARKER in req2[-1]["content"]
