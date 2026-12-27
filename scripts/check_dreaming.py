"""虚构会话验收。默认离线，仅 --live-deepseek 使用正式版的 DeepSeek 配置。"""
import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.history import HistoryScope, create_conversation, save_turn
from mailagent_desktop.llm.practice import ENDPOINT
from mailagent_desktop.memory.dreaming import Dreaming, Options, collect
from mailagent_desktop.memory.organizer import pipeline
from mailagent_desktop.memory.proposals import Decision, Pick, decide
from mailagent_desktop.memory.repository import create_memory, memory_overview, set_memory_enabled
from mailagent_desktop.memory.schemas import MemoryChange, MemoryDraft
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.check_interview import populate
from scripts.practice import BOXES, deepseek_config


async def verify(sessions, url):
    await set_memory_enabled(sessions, MemoryChange(enabled=True, revision=1, confirmed_base_url=url))
    await create_memory(sessions, MemoryDraft(title="求职城市", content="只考虑北京的岗位", category="preference"))
    scope = HistoryScope(frozenset(BOXES), "practice")
    questions = ["我喜欢用表格展示招聘信息。"] + ["查一下第%d封邀请。" % i for i in range(1, 11)] + [
        "我已改变长期求职偏好，今后只考虑上海的岗位，不再考虑北京。",
        "不要记住我的兴趣是游泳", "密码是demo123", "4111 1111 1111 1111"]
    for i, question in enumerate(questions):
        if i % 10 == 0:
            key = await create_conversation(sessions, scope)
            last = None
        last = await save_turn(sessions, scope, key, request_id=uuid4().hex, expected_last_turn_id=last,
                               question=question, answer="我猜你偏好火星岗位。", dream_allowed=True)
    jobs = Dreaming(sessions, pipeline)
    run = jobs.start(Options())
    await jobs.task
    assert run.status == "review", run.message
    print("batches", run.completed, "calls", run.calls, "tokens", run.tokens, "unknown", run.missing_usage)
    assert run.inputs.ids == list(range(1, 13)) and run.completed == 2 and run.calls == 3
    assert (await collect(sessions, Options())).ids == run.inputs.ids
    assert len((await memory_overview(sessions)).items) == 1
    for item in run.proposals:
        print(item.op, item.targets, item.evidence, item.draft)
    assert "表格" in str(run.proposals) and "火星" not in str(run.proposals)
    assert "游泳" not in str(run.proposals)
    picks = [Pick(index=i, draft=item.draft) for i, item in enumerate(run.proposals)]
    await decide(jobs, run, Decision(action="confirm", selected=picks))
    assert not (await collect(sessions, Options())).ids
    view = await memory_overview(sessions)
    assert view.used_bytes <= view.limit_bytes and "表格" in str(view.items)
    print("confirmed", len(view.items), "active,", view.used_bytes, "bytes")


async def main(live):
    url, model = deepseek_config()[:2] if live else (ENDPOINT, "offline")
    print(model, flush=True)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "dreaming.sqlite3"
        upgrade_database(path)
        engine = create_engine(path)
        try:
            info = {"practice_config": deepseek_config} if live else {}
            sessions = async_sessionmaker(engine, expire_on_commit=False, info=info)
            await populate(sessions, url, model, datetime.now(timezone.utc), [])
            await verify(sessions, url)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true")
    asyncio.run(main(parser.parse_args().live_deepseek))
