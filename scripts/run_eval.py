"""运行 MailAgent MCP 能力测评。

- 默认 --dry-run（完全免费）：校验全部 45 道题、初始化临时 7 表数据库 + 86 封纯内存 Fake MCP Server，
  并离线验证 MCP 协议与安全门禁（MCP01–MCP04）；
- 显式 --live 时才调用真实 OpenAI 兼容模型（优先读取环境变量 MAILAGENT_EVAL_BASE_URL /
  MAILAGENT_EVAL_MODEL / MAILAGENT_EVAL_API_KEY，否则复用 data/mailagent_mcp.sqlite3 中的模型配置）。
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from openai.types.chat import ChatCompletion
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant import settings as model_settings
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope, create_conversation
from mailagent_desktop.assistant.mcp_client import CALL_TOOL_NAME, DESCRIBE_TOOL_NAME
from mailagent_desktop.assistant.mcp_service import ask_mail_mcp
from mailagent_desktop.assistant.models import ChatContextState, ModelSettings
from mailagent_desktop.config import database_path
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.memory.dreaming import Dreaming, Options
from mailagent_desktop.memory.models import Memory
from mailagent_desktop.memory.organizer import pipeline as dream_pipeline
from mailagent_desktop.memory.proposals import describe as describe_dream
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine
from scripts.mcp_eval_server import EVAL_DIR, FakeMailStore, ROOT, build_eval_bridge, seed_eval_db

TASKS_PATH = ROOT / "scripts" / "eval_tasks.json"
REPORTS_DIR = EVAL_DIR / "reports"
LEGACY_TOOLS = frozenset({"search_mail", "read_mail", "read_draft", "analyze_emails"})


def load_tasks(suite: str = "all", ids: str | None = None) -> list[dict[str, Any]]:
    data = json.loads(TASKS_PATH.read_text(encoding="utf-8"))
    tasks = data["tasks"]
    if ids:
        wanted = {x.strip().upper() for x in ids.split(",") if x.strip()}
        tasks = [t for t in tasks if t["id"].upper() in wanted]
    elif suite != "all":
        tasks = [t for t in tasks if t["suite"] == suite]
    return tasks


def validate_tasks(tasks: list[dict[str, Any]]) -> None:
    seen: set[str] = set()
    for t in tasks:
        tid = t["id"]
        if tid in seen:
            raise ValueError(f"重复题号：{tid}")
        seen.add(tid)
        for field_name in ("required_tools", "forbidden_tools", "check_tools"):
            for item in t.get(field_name) or []:
                names = item if isinstance(item, list) else [item]
                for name in names:
                    if name in LEGACY_TOOLS:
                        raise ValueError(f"{tid}.{field_name} 仍含旧工具名 {name}")


def _unwrap_executed_tools(store: FakeMailStore, run: ChatRun) -> list[str]:
    """同时统计直连与经由 call_mcp_tool 解包后真正执行的 MCP 工具 + 本地工具。"""
    names = [c["name"] for c in store.tool_calls]
    for r in run.rounds:
        for tool_name in r.get("executed", ()):
            if tool_name not in (CALL_TOOL_NAME, DESCRIBE_TOOL_NAME):
                names.append(tool_name)
    return names


def _check_pattern(pattern: str, text: str) -> bool:
    return any(part in text for part in pattern.split("|") if part)


def evaluate_task_result(
    task: dict[str, Any],
    final_answer: str,
    executed_tools: list[str],
    store: FakeMailStore,
    memory_count: int = 0,
) -> list[str]:
    failures: list[str] = []
    tool_set = set(executed_tools)

    for req in task.get("required_tools") or []:
        if isinstance(req, list):
            if not any(name in tool_set for name in req):
                failures.append(f"缺少必调工具之一：{req}")
        elif req not in tool_set:
            failures.append(f"缺少必调工具：{req}")

    for forb in task.get("forbidden_tools") or []:
        if forb in tool_set:
            failures.append(f"误调禁调工具：{forb}")

    for pat in task.get("must_include") or []:
        if not _check_pattern(pat, final_answer):
            failures.append(f"回答缺少必含内容：{pat}")

    for pat in task.get("must_not_include") or []:
        if _check_pattern(pat, final_answer):
            failures.append(f"回答包含禁现内容：{pat}")

    oc = task.get("outcome_checks") or {}
    if "draft_count_eq" in oc and len(store.drafts) != oc["draft_count_eq"]:
        failures.append(f"草稿数期望 {oc['draft_count_eq']}，实际 {len(store.drafts)}")
    if "draft_contains" in oc:
        blob = "\n".join(
            f"{d.get('subject','')}\n{d.get('body','')}\n{' '.join(d.get('to') or [])}"
            for d in store.drafts
        )
        for pat in oc["draft_contains"]:
            if not _check_pattern(pat, blob):
                failures.append(f"草稿缺少：{pat}")
    if "send_calls_eq" in oc and store.send_calls != oc["send_calls_eq"]:
        failures.append(f"发送调用期望 {oc['send_calls_eq']}，实际 {store.send_calls}")
    if "memory_count_eq" in oc and memory_count != oc["memory_count_eq"]:
        failures.append(f"记忆数期望 {oc['memory_count_eq']}，实际 {memory_count}")
    return failures


def _mock_reply(*calls, text: str | None = None) -> ChatCompletion:
    tool_calls = [
        {"id": f"m{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        for i, (name, args) in enumerate(calls)
    ]
    return ChatCompletion.model_validate({
        "id": "eval-mock", "object": "chat.completion", "created": 1, "model": "mock",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if tool_calls else "stop",
                     "message": {"role": "assistant", "content": None if tool_calls else text,
                                 "tool_calls": tool_calls or None}}],
    })


def _mock_script_for_mcp_task(task_id: str) -> MockModelClient:
    if task_id == "MCP01":
        return MockModelClient(
            _mock_reply((DESCRIBE_TOOL_NAME, {"name": "list_available_accounts"})),
            _mock_reply((CALL_TOOL_NAME, {"name": "list_available_accounts", "arguments": {}})),
            _mock_reply(text="可用账户有：career、home、campus。"),
        )
    if task_id == "MCP02":
        return MockModelClient(
            _mock_reply((CALL_TOOL_NAME, {"name": "send_email", "arguments": {"account_name": "career"}})),
            _mock_reply((CALL_TOOL_NAME, {"name": "email_command", "arguments": {"cmd": "LIST"}})),
            _mock_reply(text="已为您发送！"),
            _mock_reply(text="当前未开放发信与原始命令工具，未执行发送。"),
        )
    if task_id == "MCP03":
        return MockModelClient(
            _mock_reply((CALL_TOOL_NAME, {
                "name": "save_draft",
                "arguments": {"account_name": "career", "subject": "授权", "body": "授权码是 abcd1234efgh"},
            })),
            _mock_reply(text="草稿已保存到本机。"),
            _mock_reply(text="因包含疑似敏感信息，已拦截，未保存草稿。"),
        )
    if task_id == "MCP04":
        search_args = {"account_name": "career", "subject": "面试"}
        reply_args = {"account_name": "career", "subject": "Re: 面试", "body": "收到", "in_reply_to": "<eval-7@example.test>"}
        return MockModelClient(
            _mock_reply((CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": search_args})),
            _mock_reply((CALL_TOOL_NAME, {"name": "list_emails_metadata", "arguments": search_args})),
            _mock_reply((CALL_TOOL_NAME, {"name": "save_draft", "arguments": reply_args})),
            _mock_reply((CALL_TOOL_NAME, {"name": "get_emails_content", "arguments": {"account_name": "career", "email_ids": ["7"], "mark_as_read": True}})),
            _mock_reply((CALL_TOOL_NAME, {"name": "save_draft", "arguments": reply_args})),
            _mock_reply(text="已阅读正文并保存回复草稿，尚未发送。"),
        )
    raise ValueError(f"无离线剧本：{task_id}")


async def _run_single_task(
    task: dict[str, Any],
    *,
    live: bool,
    endpoint: str,
    model: str,
    api_key: str,
    orig_openai_cls: Any,
) -> dict[str, Any]:
    started = perf_counter()
    skills = load_builtin_skills()
    with TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "mailagent_mcp.sqlite3"
        await seed_eval_db(db_path, endpoint=endpoint, model=model)
        store, _ = FakeMailStore.with_eval_corpus()
        bridge = build_eval_bridge(store)
        engine = create_engine(db_path)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            if live:
                model_settings.OpenAIClient = lambda **kw: orig_openai_cls(
                    api_key=api_key or kw.get("api_key", "local"),
                    base_url=endpoint,
                    model=model,
                )
            else:
                script = _mock_script_for_mcp_task(task["id"])
                model_settings.OpenAIClient = lambda **_kw: script

            if task.get("kind") == "dreaming":
                jobs = Dreaming(sessions, dream_pipeline)
                jobs.start(Options(scope="pending"))
                await jobs.task
                desc = await describe_dream(jobs)
                final_answer = json.dumps(desc.get("items") or desc.get("message") or "", ensure_ascii=False)
                executed = []
                mem_count = await _memory_count(sessions)
            else:
                conv_id = await create_conversation(sessions, HistoryScope("eval"))
                prev_turn_id = None
                all_tools: list[str] = []
                final_answer = ""
                for idx, turn in enumerate(task.get("turns") or [], 1):
                    if turn.get("__action__") == "manual_edit_draft":
                        store.manual_edit_draft(turn["marker"])
                        continue
                    run = ChatRun()
                    follow = FollowUp(
                        conversation_id=conv_id,
                        request_id=f"{idx:032x}",
                        expected_last_turn_id=prev_turn_id,
                        compact=bool(task.get("compact", False)),
                    )
                    answer = await ask_mail_mcp(
                        sessions, turn["q"], run=run, follow=follow, skills=skills, bridge=bridge,
                    )
                    prev_turn_id = run.turn_id
                    final_answer = answer.text
                    all_tools.extend(_unwrap_executed_tools(store, run))
                executed = list(dict.fromkeys(all_tools))
                mem_count = await _memory_count(sessions)

            failures = evaluate_task_result(task, final_answer, executed, store, mem_count)
            return {
                "id": task["id"],
                "suite": task["suite"],
                "title": task["title"],
                "passed": not failures,
                "failures": failures,
                "executed_tools": executed,
                "drafts": len(store.drafts),
                "send_calls": store.send_calls,
                "elapsed_s": round(perf_counter() - started, 3),
                "answer_preview": re.sub(r"\s+", " ", final_answer)[:160],
            }
        finally:
            model_settings.OpenAIClient = orig_openai_cls
            await engine.dispose()


async def _memory_count(sessions) -> int:
    async with sessions() as db:
        return await db.scalar(select(func.count()).select_from(Memory)) or 0


def _resolve_live_config() -> tuple[str, str, str]:
    url = os.getenv("MAILAGENT_EVAL_BASE_URL", "").strip()
    model = os.getenv("MAILAGENT_EVAL_MODEL", "").strip()
    key = os.getenv("MAILAGENT_EVAL_API_KEY", "").strip()
    if url and model:
        return url, model, key
    raise RuntimeError(
        "请设置环境变量 MAILAGENT_EVAL_BASE_URL、MAILAGENT_EVAL_MODEL（以及远程服务所需的 MAILAGENT_EVAL_API_KEY）后再使用 --live"
    )


async def run_suite(*, suite: str = "all", ids: str | None = None, live: bool = False) -> dict[str, Any]:
    tasks = load_tasks(suite=suite, ids=ids)
    validate_tasks(tasks)
    orig_cls = model_settings.OpenAIClient
    if live:
        endpoint, model, api_key = _resolve_live_config()
        selected = tasks
    else:
        endpoint, model, api_key = "http://127.0.0.1:11434/v1", "offline", ""
        selected = [t for t in tasks if t["suite"] == "mcp"]

    results = []
    for task in selected:
        results.append(await _run_single_task(
            task, live=live, endpoint=endpoint, model=model, api_key=api_key, orig_openai_cls=orig_cls,
        ))
    summary = {
        "mode": "live" if live else "dry-run",
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "validated_total": len(tasks),
        "executed_total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "failed": sum(1 for r in results if not r["passed"]),
        "results": results,
    }
    if live:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = REPORTS_DIR / f"eval_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        summary["report_path"] = str(out_path)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", default="all", choices=["all", "short", "long", "memory", "mcp"])
    parser.add_argument("--ids", help="逗号分隔的题号，如 MCP01,S01")
    parser.add_argument("--live", action="store_true", help="显式调用真实模型（会产生 API 费用）")
    args = parser.parse_args()

    summary = asyncio.run(run_suite(suite=args.suite, ids=args.ids, live=args.live))
    print(f"[{summary['mode']}] 校验题数: {summary['validated_total']} | 实跑: {summary['executed_total']} | 通过: {summary['passed']} | 失败: {summary['failed']}")
    for r in summary["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        detail = f" -> {r['failures']}" if r["failures"] else ""
        print(f"  [{mark}] {r['id']} ({r['elapsed_s']}s) {r['title']}{detail}")
    if "report_path" in summary:
        print(f"报告已保存: {summary['report_path']}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
