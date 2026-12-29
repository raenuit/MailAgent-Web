import asyncio
import json

from openai.types.completion_usage import CompletionUsage
import pytest
from sqlalchemy import update

from mailagent_desktop.assistant import summaries
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.context_manager import ContextManager
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope
from mailagent_desktop.assistant.mcp_service import MCPRunScope
from mailagent_desktop.assistant.models import ChatContextState, ChatTurn, ModelSettings
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import create_conv, mcp_env, reply  # noqa: F401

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
    monkeypatch.setattr(summaries, "PREWARM_TRIGGER_TOKENS", 14_000)
    monkeypatch.setattr(summaries, "PREWARM_STEP_TOKENS", 4_000)
    monkeypatch.setattr(summaries, "COMPACT_TRIGGER_TOKENS", 20_000)
    monkeypatch.setattr(summaries, "RECENT_TARGET_TOKENS", 8_000)


async def test_prewarm_single_flight_step_and_instant_swap(mcp_env, _scaled_thresholds):
    client, sessions, factory, _ = mcp_env
    conv_id = await create_conv(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    access = HistoryScope("r1")
    scope = MCPRunScope(sessions, "r1")
    await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])

    assert summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=10_000) is None

    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingMock(MockModelClient):
        async def chat(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().chat(*args, **kwargs)

    factory.side_effect = [BlockingMock(_digest("预热摘要S1", ["约束1"]))]
    task1 = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=15_000)
    assert task1 is not None
    await entered.wait()
    assert summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=19_000) is None
    release.set()
    assert await summaries.wait_prewarm(sessions, conv_id) == "stored"
    assert await task1 == "stored"

    small_step_task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=17_000)
    assert await small_step_task == "step_not_reached"
    assert factory.call_count == 1

    async with sessions.begin() as db:
        st = await db.get(ChatContextState, conv_id)
        st.last_prompt_tokens = 21_000
    run = ChatRun()
    unused_model = MockModelClient()
    loaded = await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
    follow = FollowUp(conversation_id=conv_id, request_id="a" * 32, expected_last_turn_id=ids[-1], compact=True)
    updated = await summaries.compact_context(sessions, access, follow, loaded, scope, unused_model, run)

    assert unused_model.requests == []
    assert run.compression_calls == 0
    assert updated.generation == 1
    assert updated.anchor_message is not None and "预热摘要S1" in updated.anchor_message["content"]


def test_delta_three_branch_state_machine():
    st = ChatContextState(conversation_id="c" * 32, generation=0, anchor_seq=10, last_prompt_tokens=18_000)
    assert summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=20, boundary_turn_id=5,
        digest_json='{"goal":"S1","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=18_000,
    ) == "stored"
    st.generation = 1
    st.anchor_seq = 16
    st.last_prompt_tokens = None
    summaries._clear_staged_fields(st)
    assert summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=24, boundary_turn_id=7,
        digest_json='{"goal":"S2","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=18_000,
    ) == "rebased"
    assert st.staged_base_tokens == 0
    st.generation = 2
    assert summaries._apply_staged_result(
        st, start_gen=0, boundary_seq=30, boundary_turn_id=9,
        digest_json='{"goal":"OLD","constraints":[],"progress":[],"open_questions":[]}',
        base_tokens=22_000,
    ) == "discarded"


async def test_timeout_fallback_double_bump_blocks_late_task(mcp_env, _scaled_thresholds, monkeypatch):
    client, sessions, factory, _ = mcp_env
    monkeypatch.setattr(summaries, "PREWARM_WAIT_SECONDS", 0.05)
    conv_id = await create_conv(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    access = HistoryScope("r1")
    scope = MCPRunScope(sessions, "r1")
    await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
    async with sessions.begin() as db:
        (await db.get(ChatContextState, conv_id)).last_prompt_tokens = 21_000

    entered = asyncio.Event()
    release = asyncio.Event()

    class HungMock(MockModelClient):
        async def chat(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().chat(*args, **kwargs)

    factory.side_effect = [HungMock(_digest("迟到旧摘要"))]
    bg_task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=21_000)
    await entered.wait()

    sync_model = MockModelClient(_digest("同步兜底摘要"))
    run = ChatRun()
    loaded = await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])
    follow = FollowUp(conversation_id=conv_id, request_id="b" * 32, expected_last_turn_id=ids[-1], compact=True)
    updated = await summaries.compact_context(sessions, access, follow, loaded, scope, sync_model, run)

    assert updated.generation == 2
    assert "同步兜底摘要" in updated.anchor_message["content"]
    release.set()
    assert await bg_task == "discarded"


async def test_prewarm_discards_on_revision_change(mcp_env, _scaled_thresholds):
    client, sessions, factory, _ = mcp_env
    conv_id = await create_conv(client)
    ids = await _seed_long(sessions, conv_id, count=10)
    access = HistoryScope("r1")
    scope = MCPRunScope(sessions, "r1")
    await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=ids[-1])

    class ChangeRevDuringChat(MockModelClient):
        async def chat(self, *args, **kwargs):
            async with sessions.begin() as db:
                await db.execute(update(ModelSettings).values(revision="changed"))
            return await super().chat(*args, **kwargs)

    factory.side_effect = [ChangeRevDuringChat(_digest("旧配置摘要"))]
    task = summaries.schedule_prewarm(sessions, access, conv_id, current_tokens=16_000)
    assert await task == "revoked"


def test_auto_10x_switches_between_cache_ride_and_delta():
    sys_prompt = "FIXED_SYSTEM"
    tools = [{"type": "function", "function": {"name": "call_mcp_tool", "parameters": {}}}]
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
    ]
    seqs = [1, 2, 3, 4]
    staged = {"role": "user", "name": "history_summary", "content": "【较早对话摘要】S1"}

    req, req_tools, stop, gap, mode = summaries._pack_cache_ride_request(
        messages, None, 4, static_system=sys_prompt, tools=tools,
        total_tokens=40_000, item_seqs=seqs, staged_anchor_msg=staged, staged_through_seq=2,
    )
    assert mode == "cache_ride" and not gap and stop == 4 and req_tools == tools

    req2, req2_tools, stop2, gap2, mode2 = summaries._pack_cache_ride_request(
        messages, None, 4, static_system=sys_prompt, tools=tools,
        total_tokens=65_000, item_seqs=seqs, staged_anchor_msg=staged, staged_through_seq=2,
    )
    assert mode2 == "delta" and not gap2 and stop2 == 4 and req2[1] == staged
