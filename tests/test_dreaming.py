import asyncio

import pytest
from sqlalchemy import delete, select

from mailagent_desktop.assistant.models import AIGrant, ChatTurn
from mailagent_desktop.memory.dreaming import Dreaming, Options, collect
from mailagent_desktop.memory.repository import MemoryConflict
from mailagent_desktop.llm.mock import MockModelClient
from test_chat import URL, frames
from test_conversation import ask, create
from test_memory_retrieval import enable, MEM
from test_summary import inbox, reply

pytestmark = pytest.mark.anyio


async def seed(inbox, questions):
    client, sessions, factory = inbox
    await enable(client)
    key = await create(client)
    models = [MockModelClient(reply()) for _ in questions]
    factory.side_effect = models
    last = None
    for i, question in enumerate(questions, 1):
        data = ask(key, question, last, i)
        data["follow"]["ignore_memory"] = question == "忽略本轮"
        event = dict(frames(await client.post(URL, json=data)))["done"]
        assert "suggestions" not in event
        last = event["turn_id"]
    assert all("propose_memory" not in str(model.requests) for model in models)
    return sessions


async def test_scope_and_filters(inbox):
    sessions = await seed(inbox, ["偏好苏州", "忽略本轮", "不要记住我的信息", "密码是abc", "旧会话"])
    async with sessions.begin() as db:
        (await db.get(ChatTurn, 5)).dream_allowed = None
        (await db.get(ChatTurn, 1)).answer = "验证码123456"
    data = await collect(sessions, Options())
    assert data.ids == [1] and not data.turns[0].answer
    assert (await collect(sessions, Options(scope="legacy"))).ids == [1, 5]
    assert not (await collect(sessions, Options(scope="memories"))).ids
    async with sessions.begin() as db:
        await db.execute(delete(AIGrant))
    async with sessions() as db:
        with pytest.raises(MemoryConflict):
            await data.verify(db)
    assert not (await collect(sessions, Options())).ids


async def test_cancel_failure_and_review_do_not_advance(inbox):
    sessions = await seed(inbox, ["我喜欢表格"])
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


def output(**data):
    import json
    result = reply()
    result.choices[0].message.content = json.dumps(data, ensure_ascii=False)
    return result


async def test_parallel_isolated_workers(inbox, monkeypatch):
    from mailagent_desktop.memory import analyzer
    from mailagent_desktop.memory.dreaming import Run
    import json

    sessions = await seed(inbox, ["我偏好上海", "我偏好南京", "我偏好广州", "我偏好北京"])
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

    inbox[2].side_effect = [Worker() for _ in range(4)]
    async with asyncio.timeout(10):
        facts = await analyzer.analyze(sessions, run)
    assert peak == 3 and run.completed == run.calls == 4
    assert [f.turn_id for f in facts] == [1, 2, 3, 4]


async def test_assistant_answer_cannot_be_evidence(inbox):
    from mailagent_desktop.memory.analyzer import analyze
    sessions = await seed(inbox, ["请查邮件"])
    async with sessions.begin() as db:
        (await db.get(ChatTurn, 1)).answer = "你喜欢杭州"
    result = output(facts=[dict(turn_id=1, kind="fact", quote="你喜欢杭州")])
    inbox[2].side_effect = [MockModelClient(result)]
    jobs = Dreaming(sessions, analyze)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "failed"
    assert (await collect(sessions, Options())).ids == [1]


def proposal(op="replace", targets=None, evidence=None, content="偏好上海"):
    return dict(op=op, targets=[1] if targets is None else targets,
                evidence=[1] if evidence is None else evidence, reason="明确变更",
                draft=None if op == "archive" else dict(title="地区", content=content, category="preference"))


async def review(inbox, items):
    from mailagent_desktop.memory.organizer import pipeline
    sessions = await seed(inbox, ["我偏好上海"])
    facts = output(facts=[dict(turn_id=1, kind="change", quote="我偏好上海")])
    inbox[2].side_effect = [MockModelClient(facts), MockModelClient(output(items=items))]
    jobs = Dreaming(sessions, pipeline)
    jobs.start(Options())
    await jobs.task
    return jobs


@pytest.mark.parametrize("items", [
    [proposal(targets=[99])], [proposal(evidence=[])], [proposal(evidence=[2])],
    [proposal(), proposal("archive")], [proposal("merge")], [proposal(content="密码是abc123")],
])
async def test_invalid_organizer_output(inbox, items):
    jobs = await review(inbox, items)
    assert jobs.run.status == "failed"
    assert (await collect(jobs.sessions, Options())).ids == [1]


async def test_review_capacity(inbox):
    from mailagent_desktop.memory.proposals import preview
    jobs = await review(inbox, [proposal(), proposal("add", [], content="汉" * 6000)])
    run = jobs.run
    assert run.status == "review" and run.calls == 2 and run.evidence == {1: ["我偏好上海"]}
    async with jobs.sessions() as db:
        size = await preview(db, run, [(p, p.draft) for p in run.proposals])
        assert size["before"] < size["limit"] < size["after"]
    assert (await collect(jobs.sessions, Options())).ids == [1]


BASE = "/api/memories"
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


async def test_review_api_archive_restore_and_snapshot(inbox):
    from mailagent_desktop.memory.retrieval import load_snapshot
    client, sessions, factory = inbox
    await seed(inbox, ["我偏好上海"])
    for name in ["第二项", "第三项", "第四项"]:
        assert (await client.post(BASE, json=proposal(content=name)["draft"])).status_code == 201
    items = [proposal(), proposal("archive", [2]), proposal("merge", [3, 4], [], "合并两项"),
             proposal("add", [], content="爱表格")]
    factory.side_effect = [MockModelClient(output(facts=[dict(turn_id=1, kind="change", quote="我偏好上海")])),
                           MockModelClient(output(items=items))]
    state = await launch(client)
    assert state["status"] == "review" and state["items"][0]["sources"][0]["quotes"] == ["我偏好上海"]
    inputs = await collect(sessions, Options())
    assert inputs.ids == [1] and len(inputs.records) == 4
    path = JOBS + "/" + state["id"]
    data = choose(items)
    data["selected"][3]["draft"]["content"] = "偏好表格"
    size = (await client.post(path + "/preview", json=data)).json()
    assert (await client.post(path + "/decision", json=data)).json()["status"] == "done"
    assert (await client.post(path + "/decision", json=data)).status_code == 409
    view = (await client.get(BASE)).json()
    assert view["used_bytes"] == size["after"] and len(view["archived"]) == 3
    assert not (await collect(sessions, Options())).ids
    snapshot = await load_snapshot(sessions, inputs.consent[1])
    assert [r.content for r in snapshot.records] == ["偏好上海", "合并两项", "偏好表格"]
    restore = BASE + "/2/restore?revision=2"
    assert len((await client.post(restore)).json()["items"]) == 4
    assert (await client.post(restore)).status_code == 409
    assert "第二项" in (await load_snapshot(sessions, inputs.consent[1])).message["content"]


async def test_atomic_rollback_and_ignore(inbox):
    from mailagent_desktop.memory import proposals as p, repository as repo
    items = [proposal("add", [], content="新偏好"), proposal()]
    jobs = await review(inbox, items)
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


async def test_revoked_review(inbox):
    from mailagent_desktop.memory import proposals as p
    jobs = await review(inbox, [proposal()])
    async with jobs.sessions.begin() as db:
        await db.execute(delete(AIGrant))
    state = await p.describe(jobs)
    assert state["status"] == "stale" and "items" not in state
    with pytest.raises(MemoryConflict):
        await p.decide(jobs, jobs.run, p.Decision(action="ignore", selected=[]))
    async with jobs.sessions() as db:
        assert (await db.get(ChatTurn, 1)).dreamed_at is None


async def test_only_existing_without_mail_grants_and_duplicate_restore(inbox):
    client, sessions, factory = inbox
    await seed(inbox, ["查一下"])
    async with sessions.begin() as db:
        await db.execute(delete(AIGrant))
    old = (await client.get(BASE)).json()["items"][0]
    factory.side_effect = [MockModelClient(output(items=[proposal("archive", evidence=[])]))]
    state = await launch(client, "memories")
    assert state["status"] == "review" and state["count"] == 0 and state["calls"] == 1
    path = JOBS + "/" + state["id"] + "/decision"
    assert (await client.post(path, json=choose(state["items"]))).json()["status"] == "done"
    assert (await client.post(BASE, json=proposal(content=old["content"])["draft"])).status_code == 201
    assert (await client.post(BASE + "/1/restore?revision=2")).status_code == 409
    assert len((await client.get(BASE)).json()["archived"]) == 1
    async with sessions() as db:
        assert (await db.get(ChatTurn, 1)).dreamed_at is None


async def test_retry_and_fixed_cutoff(inbox):
    from mailagent_desktop.memory import proposals as p
    jobs = await review(inbox, [proposal()])
    await jobs.cancel()
    client, sessions, factory = inbox
    factory.side_effect = [MockModelClient(output(facts=[])), MockModelClient(output(items=[]))]
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "review" and run.inputs.ids == [1]
    factory.side_effect = [MockModelClient(reply())]
    data = ask(await create(client), "新消息", None, 2)
    assert "done" in dict(frames(await client.post(URL, json=data)))
    await p.decide(jobs, run, p.Decision(action="ignore", selected=[]))
    assert (await collect(sessions, Options())).ids == [2]
