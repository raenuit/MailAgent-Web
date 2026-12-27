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
    db_path = tmp_path / "eval.sqlite3"
    await seed_eval(db_path, reset=True)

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
    assert "共 34 题" in proc.stdout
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
    assert "共 16 题" in proc.stdout
    assert "L08" in proc.stdout and "L15" in proc.stdout
    assert "M06" in proc.stdout and "M08" in proc.stdout


async def test_judge_parsing_and_report_comparison():
    from pathlib import Path
    from scripts.run_eval import _compare_reports, _judge_one, _parse_judge_json, _render_markdown
    from mailagent_desktop.llm.mock import MockModelClient
    from test_summary import reply

    parsed = _parse_judge_json('```json\n{"score":9,"verdict":"pass","reason":"全部正确"}\n```')
    assert parsed == {"score": 9, "verdict": "pass", "reason": "全部正确"}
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
