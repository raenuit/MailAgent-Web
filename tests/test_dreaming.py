import asyncio
import json

import pytest
from sqlalchemy import delete

from mailagent_desktop.assistant.models import ChatTurn, ModelSettings
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.memory.dreaming import Dreaming, Options, collect
from mailagent_desktop.memory.repository import MemoryConflict
from mcp_helpers import MEM, URL, ask_payload, create_conv, enable_memory, frames, mcp_env, reply  # noqa: F401

pytestmark = pytest.mark.anyio


async def seed(mcp_env, questions):
    client, sessions, factory, _ = mcp_env
    await enable_memory(client)
    key = await create_conv(client)
    models = [MockModelClient(reply("好的")) for _ in questions]
    factory.side_effect = models
    last = None
    for i, question in enumerate(questions, 1):
        data = ask_payload(key, question, last, i, ignore_memory=(question == "忽略本轮"))
        event = dict(frames(await client.post(URL, json=data)))["done"]
        last = event["turn_id"]
    return sessions


def output(**data):
    result = reply()
    result.choices[0].message.content = json.dumps(data, ensure_ascii=False)
    return result


async def test_scope_and_filters(mcp_env):
    sessions = await seed(mcp_env, ["偏好苏州", "忽略本轮", "不要记住我的信息", "密码是abc", "旧会话"])
    async with sessions.begin() as db:
        (await db.get(ChatTurn, 5)).dream_allowed = None
        (await db.get(ChatTurn, 1)).answer = "验证码123456"
    data = await collect(sessions, Options())
    assert data.ids == [1] and not data.turns[0].answer
    assert (await collect(sessions, Options(scope="legacy"))).ids == [1, 5]
    assert not (await collect(sessions, Options(scope="memories"))).ids
    async with sessions.begin() as db:
        await db.execute(delete(ModelSettings))
    async with sessions() as db:
        with pytest.raises(MemoryConflict):
            await data.verify(db)


async def test_cancel_failure_and_review_do_not_advance(mcp_env):
    sessions = await seed(mcp_env, ["我喜欢表格"])
    entered = asyncio.Event()

    async def pipeline(_, run):
        entered.set()
        await asyncio.Event().wait()

    jobs = Dreaming(sessions, pipeline)
    active = jobs.start(Options())
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(MemoryConflict):
        jobs.start(Options())
    await jobs.cancel()
    assert active.status == "cancelled"

    async def fail(*_):
        raise ValueError("secret")

    jobs.pipeline = fail
    failed = jobs.start(Options())
    await jobs.task
    assert failed.status == "failed" and "secret" not in failed.message
    jobs.pipeline = lambda *_: asyncio.sleep(0, result=[])
    review = jobs.start(Options())
    await jobs.task
    assert review.status == "review" and review.inputs.ids == [1]
    await jobs.cancel()
    assert (await collect(sessions, Options())).ids == [1]


async def test_parallel_isolated_workers(mcp_env, monkeypatch):
    from mailagent_desktop.memory import analyzer
    from mailagent_desktop.memory.dreaming import Run

    sessions = await seed(mcp_env, ["我偏好上海", "我偏好南京", "我偏好广州", "我偏好北京"])
    run = Run(inputs=await collect(sessions, Options()))
    monkeypatch.setattr(analyzer, "MAX_BATCH_TURNS", 1)
    gate = asyncio.Event()
    active = peak = 0

    class Worker(MockModelClient):
        async def chat(self, messages, **kwargs):
            nonlocal active, peak
            assert kwargs["tools"] is None and len(messages) == 2
            row, = json.loads(messages[1]["content"])
            assert row["assistant_context"] and row["user_question"].startswith("我偏好")
            active += 1
            peak = max(active, peak)
            if active == 3:
                gate.set()
            await gate.wait()
            active -= 1
            return output(facts=[dict(turn_id=row["turn_id"], kind="fact", quote=row["user_question"])])

    mcp_env[2].side_effect = [Worker() for _ in range(4)]
    async with asyncio.timeout(10):
        facts = await analyzer.analyze(sessions, run)
    assert peak == 3 and run.completed == run.calls == 4
    assert [f.turn_id for f in facts] == [1, 2, 3, 4]


async def test_assistant_answer_cannot_be_evidence(mcp_env):
    from mailagent_desktop.memory.analyzer import analyze
    sessions = await seed(mcp_env, ["请查邮件"])
    async with sessions.begin() as db:
        (await db.get(ChatTurn, 1)).answer = "你喜欢杭州"
    result = output(facts=[dict(turn_id=1, kind="fact", quote="你喜欢杭州")])
    mcp_env[2].side_effect = [MockModelClient(result)]
    jobs = Dreaming(sessions, analyze)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "failed"
    assert (await collect(sessions, Options())).ids == [1]


def proposal(op="replace", targets=None, evidence=None, content="偏好上海"):
    return dict(op=op, targets=[1] if targets is None else targets,
                evidence=[1] if evidence is None else evidence, reason="明确变更",
                draft=None if op == "archive" else dict(title="地区", content=content, category="preference"))


async def review_job(mcp_env, items):
    from mailagent_desktop.memory.organizer import pipeline
    sessions = await seed(mcp_env, ["我偏好上海"])
    facts = output(facts=[dict(turn_id=1, kind="change", quote="我偏好上海")])
    mcp_env[2].side_effect = [MockModelClient(facts), MockModelClient(output(items=items))]
    jobs = Dreaming(sessions, pipeline)
    jobs.start(Options())
    await jobs.task
    return jobs


@pytest.mark.parametrize("items", [
    [proposal(targets=[99])], [proposal(evidence=[])], [proposal(evidence=[2])],
    [proposal(), proposal("archive")], [proposal("merge")], [proposal(content="密码是abc123")],
])
async def test_invalid_organizer_output(mcp_env, items):
    jobs = await review_job(mcp_env, items)
    assert jobs.run.status == "failed"
    assert (await collect(jobs.sessions, Options())).ids == [1]


BASE = MEM
JOBS = BASE + "/dreaming"


async def launch(client, scope="pending"):
    initial = await client.post(JOBS + "/start", json={"scope": scope})
    assert initial.status_code == 200, initial.text
    async with asyncio.timeout(8):
        while True:
            state = (await client.get(JOBS)).json()
            if state["status"] != "running":
                return state
            await asyncio.sleep(.02)


def choose(items):
    return dict(action="confirm", selected=[dict(index=i, draft=p["draft"]) for i, p in enumerate(items)])


async def test_review_api_archive_restore_and_snapshot(mcp_env):
    from mailagent_desktop.memory.retrieval import load_snapshot
    client, sessions, factory, _ = mcp_env
    await seed(mcp_env, ["我偏好上海"])
    for name in ["第二项", "第三项", "第四项"]:
        assert (await client.post(BASE, json=proposal(content=name)["draft"])).status_code == 201
    items = [proposal(), proposal("archive", [2]), proposal("merge", [3, 4], [], "合并两项"),
             proposal("add", [], content="爱表格")]
    factory.side_effect = [MockModelClient(output(facts=[dict(turn_id=1, kind="change", quote="我偏好上海")])),
                           MockModelClient(output(items=items))]
    state = await launch(client)
    assert state["status"] == "review" and state["items"][0]["sources"][0]["quotes"] == ["我偏好上海"]
    inputs = await collect(sessions, Options())
    path = JOBS + "/" + state["id"]
    data = choose(items)
    data["selected"][3]["draft"]["content"] = "偏好表格"
    size = (await client.post(path + "/preview", json=data)).json()
    assert (await client.post(path + "/decision", json=data)).json()["status"] == "done"
    assert (await client.post(path + "/decision", json=data)).status_code == 409
    view = (await client.get(BASE)).json()
    assert view["used_bytes"] == size["after"] and len(view["archived"]) == 3
    snapshot = await load_snapshot(sessions, inputs.consent[1])
    assert [r.content for r in snapshot.records] == ["偏好上海", "合并两项", "偏好表格"]
    restore = BASE + "/2/restore?revision=2"
    assert len((await client.post(restore)).json()["items"]) == 4
    assert (await client.post(restore)).status_code == 409


async def test_atomic_rollback_and_ignore(mcp_env):
    from mailagent_desktop.memory import proposals as p, repository as repo
    items = [proposal("add", [], content="新偏好"), proposal()]
    jobs = await review_job(mcp_env, items)
    selected = p.Decision(**choose(items))
    for content, error in [("偏好上海", repo.MemoryDuplicate), ("长" * 6000, repo.MemoryLimitExceeded)]:
        data = p.Decision(**choose([proposal("add", [], content=content), proposal()]))
        with pytest.raises(error):
            await p.decide(jobs, jobs.run, data)
        assert len(await repo.list_memories(jobs.sessions)) == 1
    await repo.update_memory(jobs.sessions, 1, p.MemoryDraft(**proposal(content="手动改")["draft"]), revision=1)
    with pytest.raises(repo.MemoryStale):
        await p.decide(jobs, jobs.run, selected)
    assert jobs.run.status == "review" and (await collect(jobs.sessions, Options())).ids == [1]
    await p.decide(jobs, jobs.run, p.Decision(action="ignore", selected=[]))
    assert not (await collect(jobs.sessions, Options())).ids
    assert [r.content for r in await repo.list_memories(jobs.sessions)] == ["手动改"]
