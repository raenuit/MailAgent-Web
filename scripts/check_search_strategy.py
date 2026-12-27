"""3.5.10.18 原版/新版在同一个临时模拟库上交替请求。真实 API 会计费。"""
import argparse
import asyncio
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant import service
from mailagent_desktop.assistant.history import HistoryScope, create_conversation
from mailagent_desktop.storage.database import create_engine
from mailagent_desktop.llm.client import ModelError
from scripts.check_agent_acceptance import PRACTICE, ask
from scripts.practice import BOXES, deepseek_config, seed

DOCS = Path(__file__).resolve().parents[1] / "docs"
TOP = {
    "orders": (dict(PRACTICE)["orders"], [36, 39, 42]),
    "reports": ("工程团队最近两封项目周报分别完成了几个需求？按收件时间从新到旧列出。", [35, 38]),
}
CHECKS = {
    "mention": ("帮我查一下正文里提到青山大厦的邮件，告诉我具体在哪个房间。", [1]),
    "count": ("林间书店一共给我发过多少封邮件？只要数量。", []),
    "empty": ("星桥银行发来的邮件中有没有火车行程确认？只查这个发件人。", []),
    "pages": ("列出林间书店发来的所有邮件，每页最多查 5 封，按收件时间从新到旧列出全部订单号。", list(range(36, 70, 3))),
}


def completed_pairs(output):
    done = set()
    rows = [json.loads(line) for line in output.read_text(encoding="utf8").splitlines()]
    for row in rows:
        if row["status"] != "done":
            continue
        key = row["repeat"], row["case"]
        if row["question"] != (TOP | CHECKS)[key[1]][0]:
            raise ValueError("问题已变化，请新建结果文件")
        if row["variant"] == "new":
            done.add(key)
    return done.intersection((r["repeat"], r["case"]) for r in rows
                             if r["variant"] == "old" and r["status"] == "done")


async def run(output, resume=False, pages_only=False):
    url, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("需要 deepseek-flash")
    baseline = json.loads((DOCS / "search-baseline.json").read_text(encoding="utf8"))
    current = (dict(system=service.MAIL_SYSTEM, tools=service.READ_ONLY_TOOLS) if pages_only else
               json.loads((DOCS / "search-optimized.json").read_text(encoding="utf8")))
    assert baseline != current
    completed = completed_pairs(output) if resume else set()
    if len(completed) == len(TOP) * 3 + len(CHECKS):
        print("所有对照已完成，未发出请求。")
        return
    with TemporaryDirectory() as temp, output.open("a" if resume else "x", encoding="utf8") as out:
        path = Path(temp).resolve() / "practice.sqlite3"
        await seed(path, endpoint=url, model=model)
        engine = create_engine(path)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
            for i in range(3):
                cases = ({"pages": CHECKS["pages"]} if pages_only else
                         {**TOP, **(CHECKS if i == 0 else {})})
                for j, (name, (question, expected)) in enumerate(cases.items()):
                    if (i+1, name) in completed:
                        continue
                    variants = [("fixed", current)] if pages_only else [("old", baseline), ("new", current)]
                    if (i+j) % 2:
                        variants.reverse()
                    pair = []
                    for variant, data in variants:
                        key = await create_conversation(sessions, HistoryScope(frozenset(BOXES), "practice"))
                        with ExitStack() as stack:
                            stack.enter_context(patch.object(service, "MAIL_SYSTEM", data["system"]))
                            stack.enter_context(patch.object(service, "READ_ONLY_TOOLS", data["tools"]))
                            try:
                                row = await ask(sessions, key, None, name, question)
                            except ModelError as exc:
                                status = getattr(exc.__context__, "status_code", None)
                                reason = "HTTP 402 余额不足" if status == 402 else f"{exc.code} (HTTP {status})"
                                raise SystemExit(f"停止于 {name} {i+1} {variant}，模型错误 {reason}") from None
                        cards = [c["id"] if c else None for c in row["cards"]]
                        row.update(variant=variant, repeat=i+1, expected=expected, model=model,
                                   cards_match=cards == expected, recorded_at=datetime.now().astimezone().isoformat())
                        pair.append(json.dumps(row, ensure_ascii=False))
                        print(name, i+1, variant, len(row["searches"]), row["seconds"], cards, flush=True)
                    print("\n".join(pair), file=out, flush=True)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true", help="跳过已完成的成对实验")
    parser.add_argument("--pages-only", action="store_true", help="只用当前版本复测三次翻页，写入独立文件")
    args = parser.parse_args()
    if args.pages_only and args.resume:
        parser.error("分页复测请使用新文件")
    asyncio.run(run(args.output, args.resume, args.pages_only))
