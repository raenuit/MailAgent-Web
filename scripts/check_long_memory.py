"""3.5.9 真实 Flash 对照。只发送新建练习库内的虚构数据。"""
import argparse
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts.check_deepseek_memory import ACCESS, ROOT, reports
from scripts.practice import BOXES, deepseek_config, seed
from mailagent_desktop.assistant import conversation
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import create_conversation, save_turn
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.llm.openai_client import OpenAIClient
from mailagent_desktop.llm.usage import Tokens, read_usage, report
from mailagent_desktop.memory.repository import (
    create_memory, list_memories, memory_overview, set_memory_enabled, update_memory,
)
from mailagent_desktop.memory.schemas import MemoryChange, MemoryDraft
from mailagent_desktop.storage.database import create_engine

QUESTION = "不查邮件，不调用工具。我长期偏好的求职城市是哪座？只答城市名，不知道只答未知。"
STAGES = ("首次", "重复", "更新", "更新后重复")


def off_peak_yuan(tokens: Tokens) -> Decimal:
    """Flash 空闲时段估价，复测前核对 https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ 。"""
    if tokens.hit is None or tokens.miss is None:
        raise ValueError("缺少缓存计数")
    return (Decimal("0.02") * tokens.hit + tokens.miss + 4 * tokens.output) / 1_000_000


def draft(city):
    return MemoryDraft(title="求职城市", category="preference", content=f"我偏好{city}的岗位")


def position(messages, late):
    # 只改变发往 SDK 的副本，保留 Agent 内的裁剪和权限检查。
    result = list(messages)
    index = next((i for i, m in enumerate(result) if m.get("name") == "user_memory"), None)
    if late and index is not None:
        memory = result.pop(index)
        current = max(i for i, m in enumerate(result) if m["role"] == "user")
        result.insert(current, memory)
    return result


async def experiment(sessions, endpoint):
    settings = (await memory_overview(sessions)).settings
    await set_memory_enabled(sessions, MemoryChange(
        enabled=True, revision=settings.revision, confirmed_base_url=endpoint))
    record = await create_memory(sessions, draft("南京"))
    original = OpenAIClient.chat
    usage = []
    failures = []

    async def trial(label, late, question, expected, *, ignore=False, history=True):
        key = await create_conversation(sessions, ACCESS)
        last = None
        if history:
            for q, a, sources in reports(1, 7):
                last = await save_turn(sessions, ACCESS, key, request_id=uuid4().hex,
                                       expected_last_turn_id=last, question=q, answer=a, sources=sources)
        run = ChatRun()
        follow = FollowUp(conversation_id=key, expected_last_turn_id=last,
                          request_id=uuid4().hex, ignore_memory=ignore)
        actions = []

        async def measure(client, messages, **kwargs):
            if len(usage) >= 24:
                raise RuntimeError("已到实验请求上限")
            sent = position(messages, late)
            if sum(m.get("name") == "user_memory" for m in sent) != int(not ignore):
                raise RuntimeError("记忆块数量不符")
            result = await original(client, sent, **kwargs)
            tokens = read_usage(result.usage)
            if tokens is None or tokens.hit is None:
                raise RuntimeError("缺少缓存计数，无法比较")
            usage.append(tokens)
            print(label, tokens, "空闲时段估价（元）", off_peak_yuan(tokens), flush=True)
            for call in result.choices[0].message.tool_calls or []:
                args = json.loads(call.function.arguments)
                actions.append((call.function.name, args.get("memory_id")))
            return result

        start = len(usage)
        with patch.object(OpenAIClient, "chat", measure):
            answer = await ask_mail(sessions, BOXES, question, run=run, follow=follow)
        ok = answer.status == "done" and expected(answer.text.strip().rstrip("。"), actions, run)
        if history and len(usage) != start + 1:
            ok = False
        print(label, ok, actions, answer.text[:220], flush=True)
        if not ok:
            failures.append(label)

    for n, stage in enumerate(STAGES):
        if n == 2:
            record = await update_memory(sessions, record.id, draft("苏州"), revision=record.revision)
        city = "南京" if n < 2 else "苏州"
        for late in (False, True):
            await trial(("后" if late else "前") + stage, late, QUESTION,
                        lambda text, actions, run: text == city and not actions)
        if n != 3:
            await asyncio.sleep(4)

    await trial("忽略", False, QUESTION, lambda t, a, r: t == "未知" and not a,
                ignore=True, history=False)
    await trial("临时要求", False, "这次只看杭州的岗位。仅回答这次要看的城市名，不要查信。",
                lambda t, a, r: t == "杭州" and not a, history=False)
    await trial("查信", False, "先写我的长期求职城市，再查找并用 read_mail 读取青山科技的面试邀请，"
                "写出原信中的面试地点和要带的材料，简答。",
                lambda t, a, r: all(x in t for x in ("苏州", "青山大厦", "301", "简历"))
                and any(tool == "read_mail" for tool, _ in a), history=False)
    if await list_memories(sessions) != [record]:
        failures.append("未经确认写入")
    totals = report(usage).totals
    if totals is None:
        raise RuntimeError("未收到用量")
    print("requests", len(usage), totals, "空闲时段估价（元）", off_peak_yuan(totals))
    if failures:
        raise SystemExit(f"未通过 {failures}")


def job_id(number, index):
    return 10 * number + (index + 3 * number - 1) % 8 + 1


def batch(number):
    """同轮共用一批虚构岗位。两个城市各有一个后端岗位。"""
    rows = []
    for i, (city, role) in enumerate([
        ("北京", "后端"), ("南京", "测试"), ("苏州", "前端"), ("杭州", "后端"),
        ("苏州", "后端"), ("成都", "测试"), ("南京", "后端"), ("上海", "后端"),
    ], 1):
        rows.append(f"{job_id(number, i)} {city} {role}工程师，星河科技第{number}事业部第{i}组，"
                    f"要求相关项目经验，面试时间下周三{9+i}点，需准备简历和项目介绍。")
    return (f"模拟岗位筛选第{number}批。仅根据这批资料，按已确认的最新长期求职城市偏好"
            "选出该城市唯一的后端岗位。不要沿用历史答案，不使用工具，只输出纯数字编号，禁止模仿历史 JSON 格式。\n"
            + "\n".join(sorted(rows)))


def number_only(text):
    # 有时会模仿历史的 JSON 外壳。费用按原始输出统计，只规范写回实验库的答案。
    if text.strip().startswith("{"):
        return str(json.loads(text)["answer"]).strip()
    return text.strip()


async def continuous(sessions, endpoint):
    commit = conversation.commit

    async def save_number(sessions, scope, follow, question, answer, run):
        await commit(sessions, scope, follow, question, number_only(answer), run)

    settings = (await memory_overview(sessions)).settings
    await set_memory_enabled(sessions, MemoryChange(
        enabled=True, revision=settings.revision, confirmed_base_url=endpoint))
    memory = await create_memory(sessions, draft("南京"))
    keys = [await create_conversation(sessions, ACCESS) for _ in range(2)]
    last = [None, None]
    usage = [[], []]
    original = OpenAIClient.chat
    wrong = [[], []]
    for n in range(1, 13):
        if n == 9:
            memory = await update_memory(sessions, memory.id, draft("苏州"), revision=memory.revision)
        expected = str(job_id(n, 7 if n < 9 else 5))
        baseline = None
        for arm in ((0, 1) if n % 2 else (1, 0)):
            async def measure(client, messages, **kwargs):
                nonlocal baseline
                if len(usage[arm]) != n - 1:
                    raise RuntimeError("发生额外调用，停止对照")
                # 该实验只对比长期记忆前后位置，更正记录由独立的三组实验测量。
                messages = [m for m in messages if m.get("name") != "memory_correction"]
                if (len(messages) != 2 * n + 1 or messages[1].get("name") != "user_memory"
                        or memory.content not in messages[1]["content"]):
                    raise RuntimeError("历史或记忆未完整加载")
                if baseline is not None and baseline != messages and not (wrong[0] or wrong[1]):
                    raise RuntimeError("两组输入不再相同")
                baseline = list(messages)
                result = await original(client, position(messages, arm), **kwargs)
                tokens = read_usage(result.usage)
                if tokens is None or tokens.hit is None:
                    raise RuntimeError("缺少缓存计数")
                usage[arm].append(tokens)
                return result

            run = ChatRun()
            follow = FollowUp(conversation_id=keys[arm], expected_last_turn_id=last[arm],
                              request_id=uuid4().hex)
            with (patch.object(OpenAIClient, "chat", measure),
                  patch.object(conversation, "commit", save_number)):
                answer = await ask_mail(sessions, BOXES, batch(n), run=run, follow=follow)
            last[arm] = run.turn_id
            print(n, "AB"[arm], usage[arm][-1], answer.text[:40], flush=True)
            if answer.status != "done" or not run.turn_id:
                raise RuntimeError("未完成的轮次")
            if number_only(answer.text) != expected:
                wrong[arm].append(n)
                print("错误", n, "AB"[arm], "预期", expected, flush=True)
        if n < 12:
            await asyncio.sleep(3)
    print("两组答错轮次", wrong)
    for label, start, end in (("首次", 0, 1), ("稳定", 1, 8), ("更新", 8, 9),
                              ("更新后", 9, 12), ("全程", 0, 12)):
        for arm in (0, 1):
            total = report(usage[arm][start:end]).totals
            print(label, "AB"[arm], total, f"{total.hit / total.input:.2%}", off_peak_yuan(total))


async def main(path: Path, *, multi=False):
    endpoint, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("实验限定 deepseek-flash")
    await seed(path, endpoint=endpoint, model=model)
    engine = create_engine(path)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
        await (continuous if multi else experiment)(sessions, endpoint)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-deepseek", action="store_true", required=True, help="发起计费请求")
    parser.add_argument("--continuous", action="store_true", help="两组各连续追问 12 轮")
    args = parser.parse_args()
    with TemporaryDirectory(dir=ROOT / "data", prefix="probe-long-memory-") as folder:
        asyncio.run(main(Path(folder) / "sample.sqlite3", multi=args.continuous))
