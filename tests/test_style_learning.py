import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

from alembic import command
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import undefer

from mailagent_desktop.assistant.models import AIGrant
from mailagent_desktop.emails import sending
from mailagent_desktop.emails.drafts import DraftContent, create_draft, delete_draft, update_draft
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.llm.practice import PracticeClient
from mailagent_desktop.memory import proposals as prop_mod
from mailagent_desktop.memory.dreaming import Dreaming, Options, Run, collect
from mailagent_desktop.memory.models import Memory, StyleSample
from mailagent_desktop.memory.organizer import pipeline
from mailagent_desktop.memory.style_samples import (
    STYLE_ANALYZER,
    load_ready_samples,
    seal_sample,
)
from mailagent_desktop.storage.database import migration_config, upgrade_database, utc_now
from test_dreaming import BASE, JOBS, choose, launch, output, seed
from test_memory_retrieval import enable
from test_summary import inbox, reply

pytestmark = pytest.mark.anyio


def _draft(subject="项目进展", body="您好，请查收。祝好！"):
    return DraftContent(to_addresses=("alice@example.test",), subject=subject, body=body)


def _smtp(monkeypatch):
    server = MagicMock()
    server.mail.return_value = server.rcpt.return_value = server.data.return_value = (250, b"ok")
    server.factory = MagicMock(return_value=server)
    monkeypatch.setattr(sending.qq_smtp.smtplib, "SMTP_SSL", server.factory)
    monkeypatch.setattr(sending, "read_credential", AsyncMock(return_value=SecretStr("fake-code")))
    return server


async def _send_draft(client, draft):
    res = await client.post(
        f"/api/drafts/{draft.id}/send-preview",
        json=dict(account_id=draft.email_account_id, expected_version=draft.version),
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    payload.pop("review")
    payload.pop("previous")
    sent = await client.post(f"/api/drafts/{draft.id}/send", json=payload)
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "accepted"


async def _add_ready_sample(sessions, draft_id, init_body, final_body, *,
                            account_id=1, is_reply=True, init_subj="主题", final_subj="主题"):
    init_blob = await seal_sample(draft_id, "initial", init_subj, init_body)
    final_blob = await seal_sample(draft_id, "final", final_subj, final_body)
    async with sessions.begin() as db:
        row = StyleSample(
            draft_id=draft_id, account_id=account_id, is_reply=is_reply,
            initial_ciphertext=init_blob, final_ciphertext=final_blob,
            ready_at=utc_now(), created_at=utc_now(), dreamed_at=None,
        )
        db.add(row)
        await db.flush()
        return row.id


def test_style_samples_migration_round_trip(tmp_path):
    path = tmp_path / "style.sqlite3"
    upgrade_database(path)
    config = migration_config(path)
    with sqlite3.connect(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "style_samples" in tables
        indexes = {r[1] for r in db.execute("PRAGMA index_list(style_samples)")}
        assert "ix_style_samples_draft_id" in indexes
    command.downgrade(config, "b7e4a1c92d31")
    with sqlite3.connect(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "style_samples" not in tables
    command.upgrade(config, "head")
    command.check(config)


async def test_brief_confirmation_note_and_validation(inbox):
    sessions = await seed(inbox, ["好，就这样"])
    # 合法简短确认：quote 是 user_question 的连续原话，note 补充说明确认内容。
    facts = output(facts=[dict(turn_id=1, kind="fact", quote="好，就这样", note="默认用简洁分点回复")])
    items = [dict(
        op="add", targets=[], evidence=[1], reason="用户确认助手建议",
        draft=dict(title="回复风格", category="instruction", content="默认用简洁分点回复"),
    )]
    org_model = MockModelClient(output(items=items))
    inbox[2].side_effect = [MockModelClient(facts), org_model]
    jobs = Dreaming(sessions, pipeline)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "review"
    assert run.evidence == {1: ["好，就这样（默认用简洁分点回复）"]}
    sent_to_org = json.loads(org_model.requests[0]["messages"][1]["content"])
    assert sent_to_org["facts"][0]["note"] == "默认用简洁分点回复"

    # note 含敏感信息时必须拒绝。
    await jobs.cancel()
    bad = output(facts=[dict(turn_id=1, kind="fact", quote="好，就这样", note="密码是abc123")])
    inbox[2].side_effect = [MockModelClient(bad)]
    run2 = jobs.start(Options())
    await jobs.task
    assert run2.status == "failed"
    assert (await collect(sessions, Options())).ids == [1]


async def test_style_sample_lifecycle_manual_ai_unchanged_and_delete(inbox, monkeypatch):
    client, sessions, _ = inbox
    _smtp(monkeypatch)

    # 1. 手改后发送：记录加密样本并标记 ready_at。
    d1 = await create_draft(sessions, _draft(body="亲爱的，收到。祝好！"), account_id=1, ai_initial=True)
    d1 = await update_draft(sessions, d1.id, _draft(body="您好，已收到。\n顺祝商祺"), expected_version=1)
    await _send_draft(client, d1)

    # 2. 指挥 AI 改稿后发送（ai_edit=True）：同样捕获 (初稿, 终稿)。
    d2 = await create_draft(sessions, _draft(body="亲爱的，明天见。祝好！"), account_id=1, ai_initial=True)
    d2 = await update_draft(sessions, d2.id, _draft(body="您好，明天见。\n顺祝商祺"), expected_version=1, ai_edit=True)
    await _send_draft(client, d2)

    # 3. AI 初稿原样发送：删除占位行，不留样本。
    d3 = await create_draft(sessions, _draft(body="原样发出"), account_id=1, ai_initial=True)
    await _send_draft(client, d3)

    # 4. 未发送草稿删除：清理占位行。
    d4 = await create_draft(sessions, _draft(body="准备删掉"), account_id=1, ai_initial=True)
    await delete_draft(sessions, d4.id, expected_version=1)

    # 5. 非 AI 创建的手动草稿发送：不生成样本。
    d5 = await create_draft(sessions, _draft(body="手工初稿"), account_id=1, ai_initial=False)
    d5 = await update_draft(sessions, d5.id, _draft(body="手工终稿"), expected_version=1)
    await _send_draft(client, d5)

    async with sessions() as db:
        rows = list(await db.scalars(
            select(StyleSample).options(undefer(StyleSample.final_ciphertext)).order_by(StyleSample.id)
        ))
        assert [r.draft_id for r in rows] == [d1.id, d2.id]
        assert all(r.ready_at is not None and r.final_ciphertext is not None for r in rows)

    async with sessions() as db:
        loaded = await load_ready_samples(db, {1})
    assert len(loaded) == 2
    assert loaded[0].initial_body == "亲爱的，收到。祝好！"
    assert loaded[0].final_body == "您好，已收到。\n顺祝商祺"
    assert loaded[1].final_body == "您好，明天见。\n顺祝商祺"

    # 数据库列中不应出现明文。
    raw = sqlite3.connect(str(sessions.kw["bind"].url.database))
    try:
        blobs = raw.execute("SELECT initial_ciphertext, final_ciphertext FROM style_samples").fetchall()
        for init_b, final_b in blobs:
            assert "亲爱的".encode("utf-8") not in init_b
            assert "顺祝商祺".encode("utf-8") not in final_b
    finally:
        raw.close()


async def test_style_collect_filters_and_single_sample_waits(inbox):
    client, sessions, _ = inbox
    await enable(client)
    # 未发送完的占位行不应入选。
    await create_draft(sessions, _draft(body="未发送"), account_id=1, ai_initial=True)
    # 含敏感词的样本应被过滤。
    await _add_ready_sample(sessions, "sens-1", "密码是123456", "已改")
    # 正常样本 1 份（不足 MIN_STYLE_SAMPLES=2）。
    s1 = await _add_ready_sample(sessions, "ok-1", "亲爱的，好", "您好，好")
    # 另一邮箱（后续撤权）。
    await _add_ready_sample(sessions, "rev-1", "亲爱的，收到", "您好，收到", account_id=2)

    async with sessions.begin() as db:
        await db.execute(delete(AIGrant).where(AIGrant.account_id == 2))

    data = await collect(sessions, Options())
    assert data.style_ids == [s1]
    assert (await collect(sessions, Options(scope="memories"))).style_ids == []

    jobs = Dreaming(sessions, pipeline)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "done"
    assert "1/2" in run.message
    async with sessions() as db:
        assert await db.get(StyleSample, s1) is not None


async def test_style_only_dreaming_api_and_atomic_delete(inbox):
    client, sessions, factory = inbox
    await enable(client)
    s1 = await _add_ready_sample(sessions, "st-1", "亲爱的，已收到。祝好！", "您好，已收到。\n顺祝商祺")
    s2 = await _add_ready_sample(sessions, "st-2", "亲爱的，明晚见。祝好！", "您好，明晚见。\n顺祝商祺")

    style_out = output(habits=[dict(
        sample_ids=[s1, s2], scene="reply",
        habit="回复邮件时将“亲爱的”改为“您好”，落款改为“顺祝商祺”",
    )])
    org_out = output(items=[dict(
        op="add", targets=[], evidence=[], style_evidence=[s1, s2],
        reason="多组对照样本中稳定出现",
        draft=dict(title="邮件称呼与落款", category="preference",
                   content="回复邮件时使用“您好”开头，落款使用“顺祝商祺”。"),
    )])
    factory.side_effect = [MockModelClient(style_out), MockModelClient(org_out)]

    state = await launch(client)
    assert state["status"] == "review"
    assert state["count"] == 0 and state["style_count"] == 2 and state["calls"] == 2
    assert len(state["items"]) == 1
    sources = state["items"][0]["sources"]
    assert {s["kind"] for s in sources} == {"style"}
    assert {s["id"] for s in sources} == {s1, s2}

    # 审核期间样本尚未删除。
    async with sessions() as db:
        assert len(list(await db.scalars(select(StyleSample)))) == 2

    path = JOBS + "/" + state["id"] + "/decision"
    done = (await client.post(path, json=choose(state["items"]))).json()
    assert done["status"] == "done"

    async with sessions() as db:
        assert list(await db.scalars(select(StyleSample))) == []
        memories = list(await db.scalars(select(Memory)))
        assert any("顺祝商祺" in m.content for m in memories)
        assert len(memories) == 2  # enable() 预置 1 条 + 风格归纳新增 1 条


async def test_style_parallel_with_turns_and_ignore_deletes(inbox):
    sessions = await seed(inbox, ["我偏好简洁回复"])
    s1 = await _add_ready_sample(sessions, "par-1", "Hi，附件如下。Best!", "您好，附件如下。")
    s2 = await _add_ready_sample(sessions, "par-2", "Hi，已确认。Best!", "您好，已确认。")

    facts = output(facts=[dict(turn_id=1, kind="fact", quote="我偏好简洁回复")])
    habits = output(habits=[dict(sample_ids=[s1, s2], scene="all", habit="偏好去掉英文寒暄并简化结尾")])
    org = output(items=[dict(
        op="add", targets=[], evidence=[1], style_evidence=[s1, s2],
        reason="对话与风格样本一致",
        draft=dict(title="简洁沟通", category="preference", content="偏好简洁中文沟通，不加英文寒暄。"),
    )])

    class Router(MockModelClient):
        async def chat(self, messages, **kwargs):
            sys_prompt = messages[0]["content"]
            if sys_prompt.startswith("你是个人邮件写作风格分析员"):
                return habits
            if sys_prompt.startswith("你是长期记忆分析员"):
                return facts
            return org

    inbox[2].side_effect = [Router(), Router(), Router()]
    jobs = Dreaming(sessions, pipeline)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "review"
    assert run.total == 2 and run.completed == 2 and run.calls == 3

    await prop_mod.decide(jobs, run, prop_mod.Decision(action="ignore", selected=[]))
    async with sessions() as db:
        assert list(await db.scalars(select(StyleSample))) == []
        assert len(list(await db.scalars(select(Memory)))) == 1  # 仅保留 enable() 预置项


@pytest.mark.parametrize("bad_habits", [
    [dict(sample_ids=[1, 1], scene="reply", habit="重复 ID 凑数")],
    [dict(sample_ids=[1, 999], scene="reply", habit="不存在的样本")],
    [dict(sample_ids=[1, 2], scene="reply", habit="记住密码是abc123")],
])
async def test_invalid_style_findings_fail_without_deleting(inbox, bad_habits):
    client, sessions, factory = inbox
    await enable(client)
    s1 = await _add_ready_sample(sessions, "bad-1", "旧稿一", "新稿一")
    s2 = await _add_ready_sample(sessions, "bad-2", "旧稿二", "新稿二")
    habits = [dict(h, sample_ids=[s1 if x == 1 else s2 if x == 2 else x for x in h["sample_ids"]])
              for h in bad_habits]
    factory.side_effect = [MockModelClient(output(habits=habits))]
    jobs = Dreaming(sessions, pipeline)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "failed"
    async with sessions() as db:
        assert {r.id for r in await db.scalars(select(StyleSample))} == {s1, s2}


async def test_practice_client_handles_style_analyzer():
    res = await PracticeClient().chat(
        [{"role": "system", "content": STYLE_ANALYZER}, {"role": "user", "content": "[]"}],
        tools=None,
    )
    assert json.loads(res.choices[0].message.content) == {"habits": []}
