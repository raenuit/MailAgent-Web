"""直读规模对照。临时合成库，显式开启后调用真实 DeepSeek，单次运行共 15 个计费请求。"""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.agent.context import INPUT_BYTES, OUTPUT_TOKENS, request_size
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.prompts import MAIL_SYSTEM, INLINE_SYSTEM
from mailagent_desktop.assistant.settings import authorized_client
from mailagent_desktop.assistant.tools import MailSource, mail_tools
from mailagent_desktop.assistant.tools.analyze_emails import direct_bodies
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.emails.repository import source_rows
from mailagent_desktop.llm.usage import read_usage
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.check_interview import BOXES, QUESTION, populate
from scripts.check_interview_scale import samples, score
from scripts.practice import deepseek_config

SIZES = (20, 50, 100, 150, 200)


def transcript(result):
    # 固定前序工具对话，只有拿到全部候选后的主模型判断会实际请求模型。
    skill = SkillSession(load_builtin_skills())
    messages = [{"role": "system", "content": MAIL_SYSTEM + skill.prompt() + INLINE_SYSTEM},
                {"role": "user", "content": QUESTION}]
    for name, args, output in (
        ("load_skill", {"name": "interview-search"}, skill.load('{"name":"interview-search"}')),
        ("analyze_emails", {"search_refs": ["S123456789abcdef0"], "criteria": QUESTION}, result),
    ):
        call = dict(id=name, type="function", function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))
        messages.extend([dict(role="assistant", tool_calls=[call]), output.as_message(name)])
    return messages


async def prepare(sessions, cases, n):
    async with sessions() as db:
        ids = list(range(n, 0, -1))
        rows = await source_rows(db, ids)
        sources = [MailSource(rows[i].email_account_id, i, rows[i].uid_validity, rows[i].ref) for i in ids]
    async with mail_tools(sessions, BOXES) as scope:
        run = ChatRun(batch_slots=asyncio.Semaphore(1))
        result = await direct_bodies(scope, run, sources, INPUT_BYTES)
        if result is None:
            raise RuntimeError(f"{n} 封无法直读，禁止降级到分批")
        data = json.loads(result.content)
        items = data["items"]
        if (data["route"] != "direct" or data["unfinished"] or data["requests"] or len(items) != n
                or any(item["body"] != cases[i-1][2] or not item["subject"].startswith(f"X{i:03} ")
                       for item, i in zip(items, ids))):
            raise ValueError("正文校验失败")
        messages = transcript(result)
        if request_size(messages, None) > INPUT_BYTES:
            raise ValueError("请求超过上下文预算")
        return messages


def evaluate(text, cases):
    clean = re.sub(r"\[\[\d+\]\]", "", text)
    if not re.fullmatch(r"[Xx0-9\s,，、。;；]+", clean):
        # 另附解释时，仅接受每行开头有且只有一个样本编号的清单。
        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        if not lines or not all(re.match(r"^X\d{3}\s", line) and len(re.findall(r"X\d+", line)) == 1
                                for line in lines):
            return None
        clean = " ".join(line.split()[0] for line in lines)
    metrics = score(clean, cases)
    if metrics:
        chosen = set(metrics["predicted"])
        metrics["by_type"] = {
            kind: sum(i in chosen and title == kind for i, (_, title, _, _) in enumerate(cases, 1))
            for kind in ("面试改期", "平台代发", "人才月报")}
    return metrics


async def experiment(file, path):
    url, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("本实验仅使用 deepseek-flash")
    cases = samples(200)
    upgrade_database(path)
    engine = create_engine(path)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
        now = datetime.now(timezone.utc)
        await populate(sessions, url, model, now, cases)
        inputs = {n: await prepare(sessions, cases, n) for n in SIZES}
        orders = (SIZES, SIZES[::-1], (100, 20, 150, 50, 200))
        async with authorized_client(sessions, BOXES) as client:
            for repeat, order in enumerate(orders, 1):
                for n in order:
                    messages = inputs[n]
                    start = perf_counter()
                    response = await client.chat(messages, tools=None, max_tokens=OUTPUT_TOKENS)
                    seconds = round(perf_counter() - start, 3)
                    text = response.choices[0].message.content
                    usage = read_usage(response.usage)
                    cost = None if not usage or usage.hit is None else (
                        .02 * usage.hit + usage.miss + 4 * usage.output) / 1e6
                    metrics = evaluate(text, cases[:n])
                    row = dict(model=model, repeat=repeat, size=n, route="direct", verified_bodies=n,
                               seeded_at=now.isoformat(), request_bytes=request_size(messages, None),
                               digest=hashlib.sha256(json.dumps(messages).encode()).hexdigest(),
                               seconds=seconds, tokens=usage.model_dump() if usage else None,
                               estimated_yuan=cost, answer=text, score=metrics)
                    print(json.dumps(row, ensure_ascii=False), file=file, flush=True)
                    print(repeat, n, seconds, metrics and metrics["by_type"], flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf8") as file, TemporaryDirectory() as folder:
        asyncio.run(experiment(file, Path(folder) / "direct.sqlite3"))
