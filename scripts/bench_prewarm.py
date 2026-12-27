"""同步压缩 vs 异步预热压缩（及后续蹭缓存）的真实 DeepSeek Token 与延迟对照脚本。

默认使用独立临时测评库副本与唯一会话缓存隔离标记，绝不污染正式库或影响彼此 KV Cache。
"""
import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import secrets
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts.practice import deepseek_config
from scripts.seed_eval import EVAL_BOXES, EVAL_DB, ROOT, seed_eval
from mailagent_desktop.assistant import service as assistant_service, summaries
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope, create_conversation, save_turn
from mailagent_desktop.assistant.models import ChatContextState, ChatConversation, ModelSettings
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.llm.openai_client import OpenAIClient
from mailagent_desktop.llm.usage import read_usage
from mailagent_desktop.memory.models import MemorySettings
from mailagent_desktop.storage.database import create_engine, upgrade_database

REPORTS_DIR = ROOT / "data" / "eval" / "reports"


def _make_filler(tag: str, batch: int, target_chars: int, *, secret: str = "") -> str:
    unit = (
        f"[{tag}] 第 {batch} 组项目与邮件协同记录：本周已完成接口字段核对、回归用例复查、"
        "发布窗口排期与文档归档，各方确认暂不调整历史策略，常规待办维持跟踪，有变化将在例会同步。\n"
    )
    repeats = max(1, (target_chars + len(unit) - 1) // len(unit))
    body = (unit * repeats)[:target_chars]
    if secret:
        mid = len(body) // 2
        body = body[:mid] + f"\n【关键内部备注：{secret}】\n" + body[mid:]
    return body


async def _prepare_db(tmp_dir: Path, name: str, endpoint: str, model: str):
    copy_db = tmp_dir / f"{name}.sqlite3"
    shutil.copy2(EVAL_DB, copy_db)
    upgrade_database(copy_db)
    engine = create_engine(copy_db)
    sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
    async with sessions.begin() as db:
        ms_cfg = await db.get(ModelSettings, 1)
        ms_cfg.base_url = endpoint
        ms_cfg.model = model
        mem = await db.get(MemorySettings, 1)
        mem.confirmed_base_url = endpoint
        mem.enabled = True
        await db.execute(update(ChatConversation).values(confirmed_base_url=endpoint))
    return engine, sessions


def _is_compaction_call(messages: list[dict]) -> bool:
    if not messages:
        return False
    first = str(messages[0].get("content") or "")
    if first.startswith("整理较早的邮箱问答"):
        return True
    last = str(messages[-1].get("content") or "")
    return summaries.TRAIL_MARKER in last


async def _run_one_mode(tmp_dir: Path, mode: str, endpoint: str, model: str, run_nonce: str) -> dict:
    # 每次运行都用全新的等长随机标记，彻底避免跨轮次/跨模式误蹭 DeepSeek 磁盘 KV Cache。
    mode_code = {"sync": "SY", "async_plain": "AP", "async_ride": "AR"}[mode]
    tag = f"{run_nonce}-{mode_code}"
    orig_chat = OpenAIClient.chat
    orig_schedule = summaries.schedule_prewarm
    orig_svc_schedule = assistant_service.schedule_prewarm
    orig_svc_compact = assistant_service.compact_context
    orig_swap = summaries._try_swap_staged
    calls: list[dict] = []
    inline_swap_ms: list[float] = []
    active_phase = {"turn": 0, "bg": False}

    async def spied_chat(self, messages, *, tools=None, max_tokens=1024, on_delta=None):
        t0 = perf_counter()
        resp = await orig_chat(self, messages, tools=tools, max_tokens=max_tokens, on_delta=on_delta)
        elapsed_ms = round((perf_counter() - t0) * 1000.0, 1)
        u = read_usage(resp.usage)
        is_comp = _is_compaction_call(messages)
        calls.append({
            "turn": active_phase["turn"],
            "phase": "compaction" if is_comp else "main",
            "background": active_phase["bg"],
            "input": u.input if u else 0,
            "output": u.output if u else 0,
            "hit": u.hit if u else None,
            "miss": u.miss if u else None,
            "elapsed_ms": elapsed_ms,
            "msg_count": len(messages),
        })
        return resp

    async def spied_swap(*args, **kwargs):
        t0 = perf_counter()
        res = await orig_swap(*args, **kwargs)
        if res is not None:
            inline_swap_ms.append(round((perf_counter() - t0) * 1000.0, 2))
        return res

    def maybe_schedule(*args, **kwargs):
        if mode == "sync":
            return None
        if mode == "async_plain":
            kwargs["static_system"] = None
            kwargs["tools"] = None
        return orig_schedule(*args, **kwargs)

    async def maybe_compact(*args, **kwargs):
        if mode in ("sync", "async_plain"):
            kwargs["static_system"] = None
            kwargs["tools"] = None
        return await orig_svc_compact(*args, **kwargs)

    OpenAIClient.chat = spied_chat
    summaries.schedule_prewarm = maybe_schedule
    assistant_service.schedule_prewarm = maybe_schedule
    assistant_service.compact_context = maybe_compact
    summaries._try_swap_staged = spied_swap

    engine, sessions = await _prepare_db(tmp_dir, mode, endpoint, model)
    try:
        scope = HistoryScope(frozenset(EVAL_BOXES), "eval")
        conv_id = await create_conversation(sessions, scope)
        prev = None
        for i in range(1, 10):
            secret = "内部工单锚点 BENCH-731（仅在本会话说过，不在邮件里）" if i == 2 else ""
            body = _make_filler(tag, i, 4800, secret=secret)
            prev = await save_turn(
                sessions, scope, conv_id,
                request_id=uuid4().hex, expected_last_turn_id=prev,
                question=f"请归档第 {i} 份协同记录（{tag}）。",
                answer=f"已归档第 {i} 份协同记录：\n{body}",
                dream_allowed=False,
            )

        turn_prompts = [
            ("请继续归档以下第 10 份材料，不要调用任何工具，简短回复“收到第10份”即可。\n"
             + _make_filler(tag, 10, 10000)),
            ("请继续归档以下第 11 份材料，不要调用任何工具，简短回复“收到第11份”即可。\n"
             + _make_filler(tag, 11, 10500)),
            ("请继续归档以下第 12 份材料，并告诉我前面第 2 份协同记录里提到的内部工单锚点编号是什么（如需核实可查历史记录，不用查邮件）。\n"
             + _make_filler(tag, 12, 8500)),
        ]
        turn_results = []
        for idx, q in enumerate(turn_prompts, 1):
            active_phase["turn"] = idx
            active_phase["bg"] = False
            run = ChatRun()
            follow = FollowUp(
                conversation_id=conv_id, request_id=uuid4().hex,
                expected_last_turn_id=prev, compact=True,
            )
            t0 = perf_counter()
            ans = await ask_mail(sessions, EVAL_BOXES.keys(), q, run=run, follow=follow)
            turn_wall_ms = round((perf_counter() - t0) * 1000.0, 1)
            mem_events = []
            while not run.queue.empty():
                ev, payload = run.queue.get_nowait()
                if ev == "memory" and payload.get("message"):
                    mem_events.append(payload["message"])
            prev = run.turn_id

            # 等后台预热落盘完成（模拟用户阅读回复的间隙），并记下耗时与返回状态。
            active_phase["bg"] = True
            bg_t0 = perf_counter()
            bg_status = await summaries.wait_prewarm(sessions, conv_id)
            bg_wait_ms = round((perf_counter() - bg_t0) * 1000.0, 1) if bg_status is not None else 0.0
            active_phase["bg"] = False

            async with sessions() as db:
                st = await db.get(ChatContextState, conv_id)
                state_snap = {
                    "generation": st.generation,
                    "anchor_seq": st.anchor_seq,
                    "has_anchor": st.anchor_json is not None,
                    "has_staged": st.staged_anchor_json is not None,
                    "anchor_json": st.anchor_json,
                    "staged_anchor_json": st.staged_anchor_json,
                    "last_prompt_tokens": st.last_prompt_tokens,
                }
            turn_results.append({
                "turn": idx,
                "wall_ms": turn_wall_ms,
                "compression_calls": run.compression_calls,
                "memory_events": mem_events,
                "bg_status": bg_status,
                "bg_ms": bg_wait_ms,
                "state": state_snap,
                "answer": ans.text,
                "anchor_hit": "BENCH-731" in ans.text,
            })

        def _agg(subset: list[dict]) -> dict:
            inp = sum(c["input"] for c in subset)
            out = sum(c["output"] for c in subset)
            known = all(c["hit"] is not None for c in subset) if subset else True
            hit = sum(c["hit"] for c in subset) if (subset and known) else (0 if not subset else None)
            miss = sum(c["miss"] for c in subset) if (subset and known) else (0 if not subset else None)
            eff = round(hit * 0.1 + miss * 1.0, 1) if (hit is not None and miss is not None) else None
            rate = round(hit * 100.0 / inp, 1) if (hit is not None and inp > 0) else None
            return {
                "calls": len(subset), "input": inp, "output": out,
                "hit": hit, "miss": miss, "hit_rate_pct": rate,
                "effective_input": eff,
                "elapsed_ms": round(sum(c["elapsed_ms"] for c in subset), 1),
            }

        comp_calls = [c for c in calls if c["phase"] == "compaction"]
        main_calls = [c for c in calls if c["phase"] == "main"]
        sync_stall_ms = sum(c["elapsed_ms"] for c in comp_calls if not c["background"])
        return {
            "mode": mode,
            "tag": tag,
            "main": _agg(main_calls),
            "compaction": _agg(comp_calls),
            "total": _agg(calls),
            "inline_compaction_stall_ms": round(sync_stall_ms, 1),
            "inline_swap_ms": inline_swap_ms,
            "turn3_wall_ms": turn_results[-1]["wall_ms"],
            "turn3_anchor_hit": turn_results[-1]["anchor_hit"],
            "calls": calls,
            "turns": turn_results,
        }
    finally:
        OpenAIClient.chat = orig_chat
        summaries.schedule_prewarm = orig_schedule
        assistant_service.schedule_prewarm = orig_svc_schedule
        assistant_service.compact_context = orig_svc_compact
        summaries._try_swap_staged = orig_swap
        await engine.dispose()


def _print_table(results: list[dict]) -> None:
    print("\n=== 预热压缩 Token 与延迟对照 ===")
    header = (
        f"{'模式':<12} {'主input':>8} {'压input':>8} {'压hit':>8} {'压hit%':>7} "
        f"{'压等效':>8} {'总input':>8} {'总等效':>8} {'压阻塞ms':>9} {'换血ms':>8} {'T3耗时ms':>9} {'锚点':>5}"
    )
    print(header)
    print("-" * len(header))
    for r in results:
        m, c, t = r["main"], r["compaction"], r["total"]
        swap_s = str(r["inline_swap_ms"][-1]) if r["inline_swap_ms"] else "-"
        print(
            f"{r['mode']:<12} {m['input']:>8} {c['input']:>8} {str(c['hit']):>8} {str(c['hit_rate_pct'])+'%':>7} "
            f"{str(c['effective_input']):>8} {t['input']:>8} {str(t['effective_input']):>8} "
            f"{r['inline_compaction_stall_ms']:>9} {swap_s:>8} {r['turn3_wall_ms']:>9} "
            f"{'HIT' if r['turn3_anchor_hit'] else 'MISS':>5}"
        )


async def main_async(modes: list[str], save_name: str | None) -> None:
    endpoint, model, _, _ = deepseek_config()
    if not EVAL_DB.exists():
        await seed_eval(EVAL_DB, endpoint=endpoint, model=model, reset=False)
    results = []
    run_nonce = secrets.token_hex(3).upper()
    with TemporaryDirectory(prefix="mailagent-prewarm-bench-") as tmp:
        tmp_dir = Path(tmp)
        for mode in modes:
            print(f"\n[{mode}] 开始实测（model={model}, nonce={run_nonce}）...", flush=True)
            res = await _run_one_mode(tmp_dir, mode, endpoint, model, run_nonce)
            results.append(res)
            for tr in res["turns"]:
                print(
                    f"  T{tr['turn']}: wall={tr['wall_ms']}ms comp={tr['compression_calls']} "
                    f"bg={tr['bg_status']}({tr['bg_ms']}ms) mem={tr['memory_events']} "
                    f"last_tok={tr['state']['last_prompt_tokens']} staged={tr['state']['has_staged']}",
                    flush=True,
                )
    _print_table(results)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = save_name or f"prewarm-{stamp}.json"
    out_path = REPORTS_DIR / name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n明细已保存：{out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modes", default="sync,async_plain",
                        help="逗号分隔：sync, async_plain, async_ride")
    parser.add_argument("--out", help="可选：自定义输出 JSON 文件名")
    args = parser.parse_args()
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    asyncio.run(main_async(modes, args.out))


if __name__ == "__main__":
    main()
