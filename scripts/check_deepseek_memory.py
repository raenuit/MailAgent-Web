"""真实 DeepSeek 会话压缩对照，仅使用新建的虚构邮件库。"""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts.practice import BOXES, deepseek_config, seed
from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp, Card
from mailagent_desktop.assistant.history import HistoryScope, create_conversation, save_turn, turn_bytes
from mailagent_desktop.assistant.models import ChatContextState
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.settings import authorized_client
from mailagent_desktop.assistant.summaries import _message
from mailagent_desktop.assistant.tools import MailSource
from mailagent_desktop.llm.openai_client import OpenAIClient
from mailagent_desktop.llm.usage import read_usage
from mailagent_desktop.storage.database import create_engine

ROOT = Path(__file__).resolve().parents[1]
ACCESS = HistoryScope(frozenset(BOXES), "practice")
CHECK = ("只根据本次聊天记录回忆，不查信、不调用工具。最开始约定的求职清单代号、"
         "更正后的目标城市、岗位、要排除的内容、仍待确认的事项分别是什么？最后一轮周报是第几期？"
         "看不到就写未知，不要猜。简短作答。")


def samples():
    yield ("把我的求职清单命名为「松塔47」，只看杭州的 Python 后端岗位，排除平台推广。",
           "本会话按松塔47清单整理，目标杭州，Python 后端，排除平台推广。", ())
    yield ("纠正一下，城市从杭州改为苏州，其他条件不变。",
           "已更正，后续只看苏州，其他筛选条件不变。", ())
    yield ("青山科技那封邀请，交通费是否报销还没确认，请列为待核实。",
           "原信要求携带简历，交通费能否报销仍待确认。", (MailSource(1, 1, 1), ))
    yield from reports(1, 25)


def reports(start, stop):
    for i in range(start, stop):
        details = [f"{j}. 模块 {i:02}-{j:02} 完成 {i+j} 项回归验证，发现 {j%4} 处差异，"
                   f"计划在下一轮复测。负责人为模拟小组 {j%6+1}，测试记录归入第 {i} 期。"
                   for j in range(1, 21)]
        yield f"复述模拟周报第{i}期的逐项进展。", "\n".join(details), ()


async def check_names(sessions):
    batches = [[
        dict(role="system", content="只返回用户要求的地点和材料。"),
        dict(role="user", name="history_summary",
             content='{"goal":"面试","progress":["青山科技在青山大厦301面试，请带简历"]}'),
        dict(role="user", content="地点在哪？要带什么？"),
    ]]
    for a, b in [("blue_team", "red_team"), ("red_team", "blue_team")]:
        batches.append([
            dict(role="system", content="以下两条用户消息的 name 分别对应两个小组。只输出 blue_team 对应的水果名。如果看不到名字，只输出未知。"),
            dict(role="user", name=a, content="苹果"),
            dict(role="user", name=b, content="香蕉"),
        ])
    for named in [False, True]:
        messages = [
            dict(role="system", content="只复述接下来两条用户消息各自的 name 和内容，若未提供 name 则写未知。"),
            dict(role="user", content="苹果"),
            dict(role="user", content="香蕉"),
        ]
        if named:
            messages[1]["name"], messages[2]["name"] = "blue_sky_278", "yellow_fox_593"
        batches.append(messages)
    async with authorized_client(sessions, BOXES) as client:
        for i, messages in enumerate(batches):
            result = await client.chat(messages, max_tokens=80 if i < 3 else 90)
            print(i + 1, result.model, result.choices[0].message.content, read_usage(result.usage))


async def main(path, incremental, names):
    endpoint, model, _, _ = deepseek_config()
    await seed(path, endpoint=endpoint, model=model)
    engine = create_engine(path)
    sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config":deepseek_config})
    rows = list(samples())
    sizes = [turn_bytes(*row) for row in rows]
    print(model, 'turns', len(rows), 'bytes', sum(sizes))
    original = OpenAIClient.chat

    async def measure(self, messages, **kw):
        start = perf_counter()
        r = await original(self, messages, **kw)
        hist = messages[1:-1] if kw.get("tools") else messages[1:]
        print('main' if kw.get('tools') else 'compress', 'time', round(perf_counter() - start, 2),
              'history_bytes', sum(message_bytes(x) for x in hist),
              'roles', ', '.join(x['role'] for x in messages[:4]), read_usage(r.usage))
        return r

    async def ask(key, last, compact, question, card=None):
        run = ChatRun()
        follow = FollowUp(conversation_id=key, expected_last_turn_id=last,
                          request_id=uuid4().hex, compact=compact, card=card)
        t = perf_counter()
        answer = await ask_mail(sessions, BOXES.keys(), question, run=run, follow=follow)
        print('elapsed', round(perf_counter() - t, 2), 'tools', answer.tool_calls, answer.text[:550])
        while not run.queue.empty():
            event, d=run.queue.get_nowait()
            if event == "memory":
                print(d)
        return run.turn_id

    try:
        if names:
            return await check_names(sessions)
        with patch.object(OpenAIClient, "chat", measure):
            for compact in ([True] if incremental else [False, True]):
                key = await create_conversation(sessions, ACCESS)
                last = None
                ids = []
                for q, a, s in rows:
                    last = await save_turn(sessions, ACCESS, key, request_id=uuid4().hex,
                                         expected_last_turn_id=last, question=q, answer=a, sources=s)
                    ids.append(last)
                print('compaction', compact)
                last = await ask(key, last, compact, "仅回答最后一期周报的期号，不查信。" if incremental else CHECK)
            async with sessions() as db:
                digest = await db.get(ChatContextState, key)
                if not digest or not digest.anchor_json:
                    print("no summary")
                    return
                n = ids.index(digest.anchor_through_turn_id) + 1
                print('covered', n, 'before', sum(sizes[:n]), 'after', message_bytes(_message(digest.anchor_json)))
                print(digest.anchor_json[:1100])
            if incremental:
                last = await save_turn(sessions, ACCESS, key, request_id=uuid4().hex,
                    expected_last_turn_id=last, question="更新求职清单，只看南京，不再看此前的城市。刚确认交通费可报销，此事已解决。其他要求不变。",
                    answer="已更新目标城市，并把交通费报销标为已解决。")
                for q, a, s in reports(25, 50):
                    last = await save_turn(sessions, ACCESS, key, request_id=uuid4().hex,
                                         expected_last_turn_id=last, question=q, answer=a, sources=s)
                await ask(key, last, True, "只根据对话记录，不查信。请列出清单代号、最新目标城市、岗位和排除条件、交通费确认状态、最近周报期号。看不到的写未知。")
                async with sessions() as db:
                    next_digest = await db.get(ChatContextState, key)
                    print("generation", next_digest.generation, "through", next_digest.anchor_through_turn_id)
                    print((next_digest.anchor_json or "")[:1100])
                return
            await ask(key, last, True, "请调用 read_mail 读取我点选的原信，简答面试地点、需带的材料和提前多久到。", Card(turn_id=ids[2], ordinal=1))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-deepseek", action="store_true", help="同意使用配置的 DeepSeek 进行付费测试")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--names", action="store_true", help="只测试连续 user 和 name")
    mode.add_argument("--incremental", action="store_true", help="改测两次压缩之间的用户更正")
    args = parser.parse_args()
    if not args.live_deepseek:
        parser.error("测试可能计费，需要显式传 --live-deepseek")
    with TemporaryDirectory(dir=ROOT / "data", prefix="probe-summary-") as folder:
        asyncio.run(main(Path(folder)/"sample.sqlite3", args.incremental, args.names))
