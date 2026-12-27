"""3.5.10.8 对照检索规模。临时库、固定合成数据，只使用正式库的模型配置。"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from random import Random
import re
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.usage import report
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.check_interview import BOXES, MODES, QUESTION, deepseek_config, populate

SIZES = (10, 30, 100, 200)


def samples(size):
    """每十封三封有效，按组随机打散但保持改期和取消的先后。"""
    rows = []
    for i in range(size // 10):
        a, b, c, d = [f"{name}{i+1}科技" for name in ("蓝湖", "明石", "竹桥", "远野")]
        role = ("研发", "设计", "运营", "采购", "产品")[i % 5]
        day = f"1月{i+2}日"
        group = [
            (a, "面试安排", f"请您于{day}上午9点参加{role}岗一面，地点总部。", False),
            (a, "面试改期", f"您的{role}岗一面由{day}上午9点改到下午3点，地点总部。", True),
            (b, "面试邀请", f"您的安全岗初面定在{day}10点，视频会议。", False),
            (b, "取消面试", f"安全岗关闭，您的{day}初面取消。", False),
            (c, "平台代发", f"受{c}委托，邀请您参加{role}岗位技术面谈，请确认出席。", True),
            (d, "人才月报", "招聘季技巧分享，欢迎同学们围观。" + "专业发展与简历指导。" * 110
             + f"个人附信：{d}邀请您于{day}14点参加{role}岗现场面试，在一号楼。", True),
            (f"学苑{i}", "面试技巧课", "欢迎参加公开课。" + "简历修改和求职规划。" * 110, False),
            (f"山海大学{i}", "入学考核", f"请您参加{day}研究生面试。", False),
            (f"大鹏{i}", "进度反馈", "很遗憾您本次没有进入面试。", False),
            (f"Nova{i}", "Interview guide", "Campus recruiting tips. Sign up for the webinar.", False),
        ]
        order = list(range(10))
        Random(35108 + i).shuffle(order)
        for x, y in ((0, 1), (2, 3)):
            left, right = order.index(x), order.index(y)
            if left > right:
                order[left], order[right] = y, x
        rows.extend(group[j] for j in order)
    return rows


def score(text, cases):
    positive = {i for i, row in enumerate(cases, 1) if row[3]}
    ids = {int(s) for s in re.findall(r"X(\d+)", text.upper())}
    if re.search(r"\b[A-WYZ]\d+\b", text.upper()) or not ids or not ids <= set(range(1, len(cases)+1)):
        return None
    return dict(predicted=sorted(ids), fp=sorted(ids-positive), fn=sorted(positive-ids),
                accuracy=1-len(positive ^ ids)/len(cases), recall=len(ids & positive)/len(positive),
                precision=len(ids & positive)/len(ids))


class MeasuredRun(ChatRun):
    def __init__(self, **options):
        super().__init__(**options)
        self.batch_start = None
        self.batch_seconds = 0.
        self.completion_order = []

    def emit(self, event, **data):
        if event == "progress" and data.get("step") == "analyze_emails":
            self.batch_start = perf_counter()
        if event == "activity" and data.get("kind") == "batch":
            self.completion_order.append(data["batch"])
        super().emit(event, **data)

    def progress(self, event):
        if event.kind == "tool_execution_end" and self.batch_start is not None:
            self.batch_seconds += perf_counter() - self.batch_start
            self.batch_start = None
        super().progress(event)


async def trial(sessions, mode, cases, *, concurrency=3, natural=False):
    run = MeasuredRun(batch_slots=asyncio.Semaphore(3) if mode == "full" else None,
                      batch_concurrency=concurrency)
    skills = load_builtin_skills() if mode != "baseline" else None
    question = QUESTION + "只用面试、面谈、Interview各搜索一次，不补查其他词。"
    if mode == "full":
        count_rule = "" if natural else "一次"
        question += f"合并三组结果，调用{count_rule} analyze_emails。"
        question += "逐封核实全部正文。"
    start = perf_counter()
    try:
        answer = await ask_mail(sessions, BOXES, question, run=run, skills=skills)
        status, text = answer.status, answer.text
    except ModelError as exc:
        status, text = exc.code, ""
    elapsed = perf_counter() - start
    events = []
    while not run.queue.empty():
        event, data = run.queue.get_nowait()
        if event == "activity":
            events.append(data)
    used_skill = any(e["kind"] == "skill" for e in events)
    matched = used_skill == (mode != "baseline") and len(run.analyses) == int(mode == "full")
    totals = report(run.token_calls).totals
    cost = None
    if totals and totals.hit is not None and None not in run.token_calls:
        cost = (.02*totals.hit + totals.miss + 4*totals.output)/1e6
    return dict(size=len(cases), mode=mode, matched=matched, status=status, seconds=round(elapsed, 2),
                natural=natural, question=question,
                concurrency=concurrency, peak=run.batch_budget.peak if run.batch_budget else 0,
                batch_seconds=round(run.batch_seconds, 2), completion_order=run.completion_order,
                phases=Counter(run.phases), tools=sum(len(r["executed"]) for r in run.rounds),
                rounds=run.rounds, coverage={k: v for k, v in run.coverage.items() if k != "analysis_calls"},
                analysis_calls=run.analysis_calls, analyses=run.analyses, answer=text,
                score=score(text, cases) if status == "done" else None,
                tokens=totals.model_dump() if totals else None, off_peak_yuan=cost)


def repeated_analysis(row):
    groups = [c["group"] for c in row["analysis_calls"]
              if c.get("kind") == "analysis" and c.get("status") == "ok"
              and c.get("candidates") == row["size"] and c.get("requests", 0) > 0]
    return len(groups) != len(set(groups))


async def main(sizes, output, modes, widths=(3,), *, natural=False, until_repeat=False):
    url, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("仅适用 deepseek-flash")
    with output.open("x", encoding="utf8") as file, TemporaryDirectory() as folder:
        for size in sizes:
            path = Path(folder) / f"bench-{size}.sqlite3"
            upgrade_database(path)
            engine = create_engine(path)
            try:
                sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
                cases = samples(size)
                await populate(sessions, url, model, datetime.now(timezone.utc), cases)
                shift = SIZES.index(size) % len(MODES)
                trials = [(mode, width) for width in widths for mode in MODES[shift:] + MODES[:shift]
                          if mode in modes]
                for mode, width in trials:
                    row = await trial(sessions, mode, cases, concurrency=width, natural=natural)
                    print(json.dumps(row, ensure_ascii=False), file=file, flush=True)
                    print(size, mode, width, row["peak"], row["batch_seconds"], row["status"], row["matched"], row["phases"], row["seconds"], flush=True)
                    if until_repeat and repeated_analysis(row):
                        print("同一轮相同集合再次发起分析", flush=True)
                        return
                    if row["status"] in ("auth", "network", "rate_limit"):
                        raise RuntimeError("连接或授权异常，停止实验")
            finally:
                await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true", required=True)
    parser.add_argument("--sizes", nargs="+", type=int, choices=SIZES, default=SIZES)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--widths", nargs="+", type=int, choices=(1, 2, 3), default=[3])
    parser.add_argument("--natural", action="store_true", help="移除提示中的一次调用限制")
    parser.add_argument("--until-repeat", action="store_true", help="同一轮内重复分析完整集合后提前结束")
    args = parser.parse_args()
    asyncio.run(main(args.sizes, args.output, args.modes, args.widths,
                     natural=args.natural, until_repeat=args.until_repeat))
