"""3.5.10.16.8 · 仅在新建的临时练习库中运行，真实模型调用会产生费用。"""
import argparse
import asyncio
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import re
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope, create_conversation
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.tools import MailTools
from mailagent_desktop.llm.usage import report
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.check_interview import populate, QUESTION
from scripts.check_interview_scale import samples, score
from scripts.practice import seed, BOXES, deepseek_config

# 提问不指定工具、limit、是否加载技能或如何分批。
PRACTICE = [
    ("count", "有多少封邮件的主题或正文包含“面试”这个词？"),
    ("recent", "最近七天有没有面试邮件？"),
    ("all", "帮我找出所有企业发给我的面试邀请，排除广告，列出公司、岗位、时间和地点。"),
    ("five", "请逐封阅读林间书店订单101、102、103、104、105这五封邮件的完整正文，按订单号列出各有几本书。"),
    ("orders", "帮我找出林间书店最近的三封订单邮件，按收件时间从新到旧编号列出来。"),
    ("switch", "再帮我找一下最近七天的面试邀请，列出公司和时间。"),
    ("follow", "之前订单列表里的第二封邮件说了什么？告诉我订单号和书的数量。"),
]


async def ask(sessions, key, last, name, question):
    run = ChatRun(batch_slots=asyncio.Semaphore(3))
    follow = FollowUp(conversation_id=key, request_id=token_hex(16), expected_last_turn_id=last)
    searches = []
    execute = MailTools.execute

    async def observe(scope, call, **kwargs):
        if call.function.name == "search_mail":
            searches.append(json.loads(call.function.arguments))
        return await execute(scope, call, **kwargs)

    start = perf_counter()
    with patch.object(MailTools, "execute", observe):
        answer = await ask_mail(sessions, BOXES, question, run=run, skills=load_builtin_skills(), follow=follow)
    elapsed = perf_counter() - start
    activities = []
    while not run.queue.empty():
        event, data = run.queue.get_nowait()
        if event == "activity":
            activities.append(data)
    totals = report(run.token_calls).totals
    cost = None
    if totals and totals.hit is not None and None not in run.token_calls:
        cost = (.02 * totals.hit + totals.miss + 4 * totals.output) / 1e6
    return dict(case=name, question=question, status=answer.status, seconds=round(elapsed, 2),
                turn=run.turn_id, previous=last, phases=Counter(run.phases), tools=answer.tool_calls,
                rounds=run.rounds, searches=searches, activity=activities, coverage=run.coverage,
                cards=run.cards, parts=run.answer_parts, answer=answer.text, tokens=totals.model_dump() if totals else None,
                token_calls=[dict(phase=p, tokens=t.model_dump() if t else None)
                             for p, t in zip(run.phases, run.token_calls, strict=True)],
                off_peak_yuan=cost)


def alignment(row):
    """独立解析回答中的 X 编号，逐项核对紧随的实际标签，不从答案生成原信。"""
    pairs = []
    current = None
    for part in row["parts"] or []:
        if isinstance(part, str):
            for code in re.findall(r"\bX\d+\b", part.upper()):
                current = {"code": code, "linked": []}
                pairs.append(current)
        elif current is not None:
            card = row["cards"][part - 1] if part else None
            current["linked"].append(card["subject"].split()[0] if card else None)
    return pairs


async def suite(file, folder, group, url, model):
    path = folder / (group + ".sqlite3")
    if group == "practice":
        await seed(path, endpoint=url, model=model)
        tasks = PRACTICE
    else:
        upgrade_database(path)
        tasks = [(group, QUESTION)]
    engine = create_engine(path)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
        if group != "practice":
            cases = samples(200)
            await populate(sessions, url, model, datetime.now(timezone.utc), cases)
        for name, question in tasks:
            if name not in ("switch", "follow"):
                key = await create_conversation(sessions, HistoryScope(frozenset(BOXES), "practice"))
                last = None
            # 仅在对照进程跳过全文试装，其余工具、用户问题及模型参数沿用同一配置。
            route = patch("mailagent_desktop.assistant.tools.analyze_emails.direct_bodies",
                          return_value=None) if group == "forced_batch" else nullcontext()
            with route:
                row = await ask(sessions, key, last, name, question)
            if group != "practice":
                row["score"] = score(row["answer"], cases)
                row["alignment"] = alignment(row)
            row.update(model=model, recorded_at=datetime.now().astimezone().isoformat())
            print(json.dumps(row, ensure_ascii=False), file=file, flush=True)
            print(name, row["status"], row["seconds"], row["phases"], row["tools"], flush=True)
            last = row["turn"]
            if group != "practice" and last and len(row["alignment"]) >= 11:
                question = "请读刚才清单的第2项、第11项和最后一项的原信，依次告诉我主题开头的样本编号和公司。"
                check = await ask(sessions, key, last, group + "_follow", question)
                check["expected"] = [row["alignment"][i]["code"] for i in (1, 10, -1)]
                check["alignment"] = alignment(check)
                check.update(model=model, recorded_at=datetime.now().astimezone().isoformat())
                print(json.dumps(check, ensure_ascii=False), file=file, flush=True)
                print(check["case"], check["status"], check["seconds"], flush=True)
    finally:
        await engine.dispose()


async def main(args):
    url, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("仅适用 deepseek-flash")
    with args.output.open("x", encoding="utf8") as file, TemporaryDirectory() as folder:
        for group in args.groups:
            await suite(file, Path(folder), group, url, model)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", required=True, action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--groups", nargs="+", choices=["practice", "scale", "forced_batch"], default=["practice", "scale"])
    asyncio.run(main(parser.parse_args()))
