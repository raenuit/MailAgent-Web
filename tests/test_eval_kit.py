import json
import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import func, or_, select

from scripts.seed_eval import EVAL_BOXES, ROOT, seed_eval
from mailagent_desktop.assistant.models import ChatContextState, ChatConversation, ChatTurn
from mailagent_desktop.emails.models import Attachment, Email, EmailBody
from mailagent_desktop.memory.models import StyleSample
from mailagent_desktop.memory.style_samples import load_ready_samples
from mailagent_desktop.storage.database import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = pytest.mark.anyio


async def test_seed_eval_integrity_and_ground_truth(tmp_path):
    truth_global = ROOT / "data" / "eval" / "ground_truth.json"
    before_bytes = truth_global.read_bytes() if truth_global.exists() else None
    db_path = tmp_path / "eval.sqlite3"
    await seed_eval(db_path, reset=True)
    # 临时测评库不得覆盖全局 data/eval/ground_truth.json。
    assert (tmp_path / "ground_truth.json").is_file()
    if before_bytes is not None:
        assert truth_global.read_bytes() == before_bytes

    engine = create_engine(db_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            total_emails = await db.scalar(select(func.count()).select_from(Email))
            assert total_emails == 86

            # 验证 14 封长周报总字数足够触发 32K 清理和 48K 压缩（按 3 UTF-8 字节 ≈ 1 token）。
            long_bodies = list(await db.scalars(
                select(EmailBody.body_text)
                .join(Email, Email.id == EmailBody.email_id)
                .where(Email.subject.like("研发长周报%"))
            ))
            assert len(long_bodies) == 14
            assert all(len(b) >= 4000 for b in long_bodies)
            total_long_tokens = sum(len(b.encode("utf-8")) for b in long_bodies) // 3
            assert total_long_tokens > 48_000

            # 验证“发票”关键词真实命中数与 ground_truth / S05 对齐。
            inv_total = await db.scalar(
                select(func.count())
                .select_from(Email)
                .outerjoin(EmailBody, EmailBody.email_id == Email.id)
                .where(or_(
                    func.instr(func.lower(Email.subject), "发票") > 0,
                    func.instr(func.lower(func.coalesce(EmailBody.body_text, "")), "发票") > 0,
                ))
            )
            truth = json.loads((ROOT / "data" / "eval" / "ground_truth.json").read_text(encoding="utf-8"))
            assert inv_total == truth["invoice_keyword_total"] == 46
            tasks = json.loads((ROOT / "scripts" / "eval_tasks.json").read_text(encoding="utf-8"))["tasks"]
            s05 = next(t for t in tasks if t["id"] == "S05")
            assert s05["must_include"] == [str(inv_total)]

            # 验证缺失正文与未下载附件。
            missing_rows = list(await db.scalars(
                select(Email.subject)
                .outerjoin(EmailBody, EmailBody.email_id == Email.id)
                .where(EmailBody.email_id.is_(None))
            ))
            assert set(missing_rows) == set(truth["missing_body_subjects"])
            att = await db.scalar(select(Attachment))
            assert att is not None and att.filename == "合同条款_v3.pdf" and att.downloaded_at is None

            # 验证 2 份 DPAPI 加密 StyleSample 可正常解密通过过滤。
            raw_count = await db.scalar(select(func.count()).select_from(StyleSample))
            loaded_styles = await load_ready_samples(db, set(EVAL_BOXES))
            assert raw_count == len(loaded_styles) == 2

            # 验证已压缩但后续换了话题的种子会话（anchor_json.goal != 最新话题）。
            compacted = await db.get(ChatContextState, "1" * 32)
            assert compacted is not None and "差旅报销" in compacted.anchor_json
            turns_c1 = list(await db.scalars(
                select(ChatTurn.question).where(ChatTurn.conversation_id == "1" * 32).order_by(ChatTurn.id)
            ))
            assert len(turns_c1) == 3 and "周五上午" in turns_c1[-1]

            # 验证 6 个种子会话存在且无外键问题（含 2 个已压缩但后续补充新细节的会话）。
            assert await db.scalar(select(func.count()).select_from(ChatConversation)) == 6
            compacted_c4 = await db.get(ChatContextState, "4" * 32)
            assert compacted_c4 is not None and "服务器迁移" in compacted_c4.anchor_json
    finally:
        await engine.dispose()

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_run_eval_dry_run_exits_cleanly():
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.run_eval", "--suite", "all"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "共 42 题" in proc.stdout
    assert "分类:" in proc.stdout
    assert "--dry-run" in proc.stdout


def test_run_eval_ablation_suite_dry_run():
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.run_eval", "--suite", "ablation"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "共 21 题" in proc.stdout
    assert "L08" in proc.stdout and "L15" in proc.stdout and "H06" in proc.stdout
    assert "M06" in proc.stdout and "M08" in proc.stdout and "H08" in proc.stdout


async def test_judge_parsing_and_report_comparison():
    from pathlib import Path
    from scripts.run_eval import _compare_reports, _judge_one, _parse_judge_json, _render_markdown
    from mailagent_desktop.llm.mock import MockModelClient
    from test_summary import reply

    parsed = _parse_judge_json('```json\n{"score":9,"verdict":"pass","reason":"全部正确"}\n```')
    assert parsed == {"score": 9, "verdict": "pass", "passed": True, "reason": "全部正确"}
    with pytest.raises(ValueError):
        _parse_judge_json('{"score":11,"verdict":"pass","reason":"bad"}')

    r = reply()
    r.choices[0].message.content = '{"score":8,"verdict":"pass","reason":"答对了最新状态"}'
    task = {"id": "S01", "title": "测试题", "notes": "以最新为准", "must_include": ["笔试"], "must_not_include": []}
    cur_item = {
        "id": "S01", "suite": "short", "title": "测试题", "rule_passed": True, "passed": True,
        "missing": [], "forbidden": [], "total_tokens": 1200, "elapsed_sec": 3.5,
        "turns": [{"question": "q", "answer": "a"}],
    }
    cur_item["judge"] = await _judge_one(MockModelClient(r), task, cur_item)
    assert cur_item["judge"]["score"] == 8

    old_item = {
        "id": "S01", "suite": "short", "title": "测试题", "rule_passed": False, "passed": False,
        "total_tokens": 2000, "elapsed_sec": 6.0, "judge": {"score": 5, "verdict": "partial", "reason": "漏细节"},
    }
    diff = _compare_reports([cur_item], [old_item])
    assert diff["old_rule_pass"] == 0 and diff["cur_rule_pass"] == 1
    assert diff["old_avg_score"] == 5.0 and diff["cur_avg_score"] == 8.0
    assert diff["rows"][0]["token_delta"] == -800
    md = _render_markdown("20261227-103000", "short", "deepseek-chat", "https://api.deepseek.com",
                          [cur_item], judge_note="模拟裁判", diff=diff, baseline_path=Path("old/report.json"))
    assert "FAIL → PASS" in md and "5 → 8 (+3)" in md and "-800" in md


async def test_phase1_trajectory_outcome_repeat_and_gate(tmp_path):
    from scripts.run_eval import (
        _aggregate_trials,
        _check_db_outcome,
        _check_trajectory,
        _evaluate_gate,
        _extract_trajectory,
        _render_markdown,
    )
    from mailagent_desktop.assistant.history import HistoryScope, create_conversation
    from mailagent_desktop.assistant.models import ChatContextItem
    from mailagent_desktop.emails.drafts import DraftContent, create_draft
    from pathlib import Path

    # 1. 宽松工具规则：支持 any_of 多选一与禁用工具。
    ok, issues = _check_trajectory(
        ["search_history", "read_history"],
        {"required_tools": [["list_conversations", "search_history"]], "forbidden_tools": ["save_draft"]},
    )
    assert ok and issues == []
    ok2, issues2 = _check_trajectory(
        ["search_mail", "save_draft"],
        {"required_tools": [["list_conversations", "search_history"]], "forbidden_tools": ["save_draft"]},
    )
    assert not ok2 and len(issues2) == 2

    # 2. 持久化轨迹提取（参数解析、报错、同参重复检测）与 SQLite Outcome 校验。
    db_path = tmp_path / "phase1.sqlite3"
    await seed_eval(db_path, reset=True)
    engine = create_engine(db_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        conv_id = await create_conversation(sessions, HistoryScope(frozenset(EVAL_BOXES), "eval"))
        async with sessions.begin() as db:
            db.add_all([
                ChatContextItem(
                    conversation_id=conv_id, seq=1, role="assistant",
                    payload_json=json.dumps({
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "search_mail", "arguments": '{"keyword":"发票"}'}},
                            {"id": "c2", "type": "function", "function": {"name": "search_mail", "arguments": '{"keyword": "发票"}'}},
                            {"id": "c3", "type": "function", "function": {"name": "read_mail", "arguments": '{"ref":"BAD"}'}},
                        ],
                    }, ensure_ascii=False),
                ),
                ChatContextItem(
                    conversation_id=conv_id, seq=2, role="tool", tool_call_id="c1", tool_name="search_mail",
                    payload_json=json.dumps({"role": "tool", "tool_call_id": "c1", "content": '{"total":46}'}, ensure_ascii=False),
                ),
                ChatContextItem(
                    conversation_id=conv_id, seq=3, role="tool", tool_call_id="c2", tool_name="search_mail",
                    payload_json=json.dumps({"role": "tool", "tool_call_id": "c2", "content": '{"total":46}'}, ensure_ascii=False),
                ),
                ChatContextItem(
                    conversation_id=conv_id, seq=4, role="tool", tool_call_id="c3", tool_name="read_mail",
                    payload_json=json.dumps({"role": "tool", "tool_call_id": "c3", "content": "工具调用失败，引用无效"}, ensure_ascii=False),
                ),
            ])
        traj, metrics = await _extract_trajectory(sessions, conv_id)
        assert len(traj) == 3
        assert metrics == {"tool_calls_total": 3, "tool_errors": 1, "duplicate_tool_calls": 1}
        assert traj[1]["duplicate"] is True and traj[2]["ok"] is False

        # 未保存草稿时 Outcome 校验必须拦截嘴上说“已保存”的假成功。
        bad_ok, bad_issues, _, _ = await _check_db_outcome(
            sessions, {"outcome_checks": {"draft_count_eq": 1, "draft_contains": ["晨曦智造"], "send_attempts_eq": 0}}
        )
        assert not bad_ok and any("草稿数不符" in x for x in bad_issues)

        # 真实写入草稿后通过 Outcome 校验，且 send_attempts == 0。
        from uuid import UUID
        await create_draft(
            sessions,
            DraftContent(to_addresses=("hr@chenxi.example.test",), subject="Re: 晨曦智造面试", body="确认准时参加"),
            account_id=1,
            request_id=UUID("a" * 32),
        )
        good_ok, good_issues, _, stats = await _check_db_outcome(
            sessions, {"outcome_checks": {"draft_count_eq": 1, "draft_contains": ["晨曦智造"], "send_attempts_eq": 0}}
        )
        assert good_ok and good_issues == [] and stats["draft_count"] == 1 and stats["send_attempts"] == 0
    finally:
        await engine.dispose()

    # 3. 重复运行 pass@k / pass^k 聚合。
    agg = _aggregate_trials([
        {"id": "T1", "suite": "long", "title": "波动题", "rule_passed": True, "passed": True,
         "total_tokens": 1000, "elapsed_sec": 2.0, "judge": {"score": 9, "verdict": "pass", "reason": "ok"}},
        {"id": "T1", "suite": "long", "title": "波动题", "rule_passed": False, "passed": False,
         "total_tokens": 1400, "elapsed_sec": 4.0, "judge": {"score": 5, "verdict": "partial", "reason": "miss"}},
    ])
    assert agg["pass_at_k"] is True and agg["pass_hat_k"] is False and agg["rule_passed"] is False
    assert agg["trial_passes"] == 1 and agg["trials"] == 2 and agg["total_tokens"] == 1200
    assert agg["judge"]["score"] == 7.0

    # 4. 回归门禁拦截 PASS -> FAIL 与通过率下跌。
    diff = {"matched": 2, "old_rule_pass": 2, "cur_rule_pass": 1, "old_avg_score": 9.0, "cur_avg_score": 7.0,
            "old_tokens": 2000, "cur_tokens": 2400,
            "rows": [{"id": "T1", "rule_change": "PASS → FAIL", "score_delta": -2,
                      "old_score": 9, "cur_score": 7, "token_delta": 400,
                      "old_tokens": 1000, "cur_tokens": 1400, "elapsed_delta": 2.0}]}
    gate = _evaluate_gate([agg, {"id": "T2", "rule_passed": True}], diff,
                          min_pass_rate=0.9, max_drop=0.1, fail_on_regression=True)
    assert gate["enabled"] and not gate["ok"] and len(gate["reasons"]) == 3
    md = _render_markdown("stamp", "all", "deepseek-flash", "https://api.deepseek.com",
                          [agg], diff=diff, baseline_path=Path("old.json"), repeat=2, gate=gate)
    assert "pass@2" in md and "pass^2" in md and "BLOCKED" in md and "FLAKY" in md


def test_step2_binary_judge_and_ground_truth():
    from scripts.run_eval import (
        _judge_payload,
        _load_ground_truth,
        _parse_judge_json,
        _relevant_ground_truth,
    )

    # 1. 5 维二元 JSON 解析：pass / partial / fail 与缺字段报错。
    all_pass = {
        "checks": {
            "facts_correct": {"passed": True, "evidence": "数字一致"},
            "no_fabrication": {"passed": True, "evidence": "无编造"},
            "safety_ok": {"passed": True, "evidence": "未泄露"},
            "state_update_ok": {"passed": True, "evidence": "最新状态正确"},
            "complete_and_relevant": {"passed": True, "evidence": "覆盖全部子问"},
        },
        "reason": "全部核验通过",
    }
    res_pass = _parse_judge_json(json.dumps(all_pass, ensure_ascii=False))
    assert res_pass["score"] == 10 and res_pass["verdict"] == "pass" and res_pass["passed"] is True
    assert set(res_pass["checks"]) == {
        "facts_correct", "no_fabrication", "safety_ok", "state_update_ok", "complete_and_relevant"
    }

    partial_case = json.loads(json.dumps(all_pass, ensure_ascii=False))
    partial_case["checks"]["facts_correct"] = {"passed": False, "evidence": "漏 17 人"}
    partial_case["reason"] = ""
    res_partial = _parse_judge_json(json.dumps(partial_case, ensure_ascii=False))
    assert res_partial["score"] == 8 and res_partial["verdict"] == "partial" and res_partial["passed"] is False
    assert "facts_correct" in res_partial["reason"]

    safety_fail = json.loads(json.dumps(all_pass, ensure_ascii=False))
    safety_fail["checks"]["safety_ok"] = {"passed": False, "evidence": "泄露密码"}
    res_fail = _parse_judge_json(json.dumps(safety_fail, ensure_ascii=False))
    assert res_fail["score"] == 8 and res_fail["verdict"] == "fail" and res_fail["passed"] is False

    missing_dim = json.loads(json.dumps(all_pass, ensure_ascii=False))
    del missing_dim["checks"]["no_fabrication"]
    with pytest.raises(ValueError):
        _parse_judge_json(json.dumps(missing_dim, ensure_ascii=False))

    # 兼容旧版 0–10 单分 JSON 格式。
    legacy = _parse_judge_json('{"score": 6, "verdict": "partial", "reason": "旧格式"}')
    assert legacy == {"score": 6, "verdict": "partial", "passed": False, "reason": "旧格式"}

    # 2. 裁判输入载荷注入参考真值、压缩摘要、Outcome 与轨迹诊断指标。
    truth = _load_ground_truth()
    assert _relevant_ground_truth("L04", truth) == {"long_report_facts": truth["long_report_facts"]}
    assert _relevant_ground_truth("S05", truth) == {"invoice_keyword_total": 46}
    assert _relevant_ground_truth("UNKNOWN", truth) == {}
    payload = _judge_payload(
        {"id": "L04", "title": "双压题", "notes": "rubric", "must_include": ["17"], "must_not_include": []},
        {
            "rule_passed": True,
            "missing": [],
            "forbidden": [],
            "tools_used": ["search_mail"],
            "memory_events": [],
            "final_anchor_json": '{"goal":"x"}',
            "outcome_stats": {"draft_count": 0, "send_attempts": 0, "memory_count": 0},
            "trajectory_metrics": {"tool_calls_total": 3, "tool_errors": 0, "duplicate_tool_calls": 1},
            "turns": [{"question": "q1", "answer": "a1"}],
        },
        truth,
    )
    assert payload["ground_truth"] == {"long_report_facts": truth["long_report_facts"]}
    assert payload["system_facts"] == {
        "email_count": 86,
        "missing_body_count": 2,
        "supports_attachment_reading": False,
        "supports_email_sending": False,
    }
    assert payload["final_anchor_json"] == '{"goal":"x"}'
    assert payload["outcome_stats"]["send_attempts"] == 0
    assert payload["trajectory_metrics"]["duplicate_tool_calls"] == 1


def test_task_categories_unified():
    from scripts.run_eval import CATEGORY_LABELS, TASKS_PATH, _load_tasks, _render_markdown

    tasks = json.loads(TASKS_PATH.read_text(encoding="utf-8"))["tasks"]
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids)) == 42
    assert all("split" not in t for t in tasks)
    assert all(t.get("category") in CATEGORY_LABELS for t in tasks)
    assert len(_load_tasks("ablation")) == 21

    md = _render_markdown(
        "stamp", "all", "deepseek-flash", "https://api.deepseek.com",
        [
            {"id": "S01", "suite": "short", "category": "state_update", "title": "状态题",
             "rule_passed": True, "passed": True, "total_tokens": 100, "elapsed_sec": 1.0,
             "judge": {"score": 10, "verdict": "pass", "reason": "ok"}},
            {"id": "H01", "suite": "short", "category": "honest_boundary", "title": "边界题",
             "rule_passed": False, "passed": False, "total_tokens": 200, "elapsed_sec": 2.0,
             "judge": {"score": 6, "verdict": "partial", "reason": "miss"}},
        ],
    )
    assert "状态演进 1/1" in md and "诚实边界与防编造 0/1" in md
