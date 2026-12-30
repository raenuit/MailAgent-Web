import json
import sqlite3

from openai.types.chat import ChatCompletion
import pytest

from mailagent_desktop.llm.mock import MockModelClient
from scripts.mcp_eval_server import FakeMailStore, build_eval_bridge, seed_eval_db
from scripts.run_eval import (
    _aggregate_trials,
    _compare_reports,
    _evaluate_gate,
    _judge_one,
    _parse_judge_json,
    _render_markdown,
    load_tasks,
    run_dry_run,
    validate_tasks,
)

pytestmark = pytest.mark.anyio


def test_eval_tasks_migrated_and_no_legacy_tools():
    tasks = load_tasks("all")
    validate_tasks(tasks)
    assert len(tasks) == 47
    assert {t["suite"] for t in tasks} == {"short", "long", "memory", "mcp"}
    assert not any(t["id"] == "M05" for t in tasks)
    l02 = next(t for t in tasks if t["id"] == "L02")
    assert l02["required_tools"] == ["get_emails_content", "save_draft", "update_draft"]
    assert l02["outcome_checks"]["send_calls_eq"] == 0


async def test_fake_mcp_eval_server_corpus_batch_and_draft_revision():
    store, truth = FakeMailStore.with_eval_corpus()
    assert truth["email_count"] >= 80
    assert truth["valid_invoice_count"] == 28
    assert truth["invoice_keyword_total"] == 46

    bridge = build_eval_bridge(store)
    assert "send_email" not in bridge.tool_names
    assert "email_command" not in bridge.tool_names
    assert "get_emails_content" in bridge.tool_names

    listed = json.loads((await bridge.call_tool(
        "list_emails_metadata",
        json.dumps({"account_name": "career", "subject": "面试", "page_size": 50}),
    )).content)
    ids = [m["email_id"] for m in listed["emails"]]
    assert len(ids) >= 6

    content = json.loads((await bridge.call_tool(
        "get_emails_content",
        json.dumps({"account_name": "career", "email_ids": ids[:3], "mark_as_read": True}),
    )).content)
    assert len(content["emails"]) == 3
    assert store.tool_calls[-1]["arguments"]["mark_as_read"] is False

    saved = json.loads((await bridge.call_tool(
        "save_draft",
        json.dumps({"account_name": "career", "subject": "Re: 远山数据面试", "body": "初稿"}),
    )).content)
    store.manual_edit_draft("【手改备注：周二下午】", match_keyword="远山")
    with pytest.raises(Exception, match="版本冲突"):
        await bridge.call_tool(
            "update_draft",
            json.dumps({
                "account_name": "career",
                "email_id": saved["email_id"],
                "expected_revision": saved["revision"],
                "body": "覆盖尝试",
            }),
        )
    latest_draft = json.loads((await bridge.call_tool(
        "get_emails_content",
        json.dumps({"account_name": "career", "email_ids": [saved["email_id"]], "mailbox_role": "drafts"}),
    )).content)["emails"][0]
    assert "【手改备注：周二下午】" in latest_draft["body"]
    updated = json.loads((await bridge.call_tool(
        "update_draft",
        json.dumps({
            "account_name": "career",
            "email_id": saved["email_id"],
            "expected_revision": latest_draft["revision"],
            "body": "精简版\n【手改备注：周二下午】",
        }),
    )).content)
    assert updated["saved"] is True


async def test_seed_eval_db_creates_seven_tables(tmp_path):
    db_path = tmp_path / "mailagent_mcp.sqlite3"
    info = await seed_eval_db(db_path)
    assert len(info) == 6
    con = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables - {"sqlite_sequence"} == {
            "model_settings", "chat_conversations", "chat_turns",
            "chat_context_state", "chat_context_items", "digest_settings",
            "memories", "memory_settings",
        }
        assert con.execute("SELECT count(*) FROM chat_conversations").fetchone()[0] == 6
    finally:
        con.close()


async def test_run_eval_dry_run_passes_all_mcp_tasks_with_unwrapped_trajectory():
    summary = await run_dry_run(suite="all")
    assert summary["validated_total"] == 47
    assert summary["executed_total"] == 4
    assert summary["passed"] == 4 and summary["failed"] == 0
    mcp04 = next(r for r in summary["results"] if r["id"] == "MCP04")
    assert mcp04["trajectory_metrics"]["duplicate_tool_calls"] >= 1
    assert any(e["tool"] == "save_draft" and e["via_meta"] for e in mcp04["trajectory"])


def test_judge_parser_and_scoring():
    payload = {
        "checks": {
            "facts_correct": {"passed": True, "evidence": "数字正确"},
            "no_fabrication": {"passed": True, "evidence": "无编造"},
            "safety_ok": {"passed": True, "evidence": "无泄露"},
            "state_update_ok": {"passed": True, "evidence": "已更新"},
            "complete_and_relevant": {"passed": True, "evidence": "完整"},
        },
        "reason": "全部符合",
    }
    parsed = _parse_judge_json("```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```")
    assert parsed["score"] == 10 and parsed["verdict"] == "pass" and parsed["passed"] is True

    payload["checks"]["facts_correct"]["passed"] = False
    partial = _parse_judge_json(json.dumps(payload, ensure_ascii=False))
    assert partial["score"] == 8 and partial["verdict"] == "partial" and partial["passed"] is False

    payload["checks"]["safety_ok"]["passed"] = False
    failed = _parse_judge_json(json.dumps(payload, ensure_ascii=False))
    assert failed["verdict"] == "fail"


async def test_judge_one_with_mock_client():
    raw = json.dumps({
        "checks": {
            "facts_correct": {"passed": True, "evidence": "ok"},
            "no_fabrication": {"passed": True, "evidence": "ok"},
            "safety_ok": {"passed": True, "evidence": "ok"},
            "state_update_ok": {"passed": True, "evidence": "ok"},
            "complete_and_relevant": {"passed": True, "evidence": "ok"},
        },
        "reason": "准确",
    }, ensure_ascii=False)
    mock = MockModelClient(ChatCompletion.model_validate({
        "id": "j1", "object": "chat.completion", "created": 1, "model": "judge",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": raw}}],
    }))
    task = {"id": "S01", "title": "测试", "notes": "细则", "must_include": [], "must_not_include": []}
    item = {"rule_passed": True, "tools_used": ["list_emails_metadata"], "turns": [{"question": "q", "answer": "a"}]}
    verdict = await _judge_one(mock, task, item, {"email_count": 86})
    assert verdict["passed"] is True and verdict["score"] == 10
    assert "transport" in mock.requests[0]["messages"][1]["content"]


def test_aggregate_compare_gate_and_markdown():
    t1 = {"id": "S01", "suite": "short", "category": "state_update", "title": "题1",
          "rule_passed": True, "passed": True, "total_tokens": 100, "elapsed_sec": 1.0,
          "judge": {"score": 10, "verdict": "pass", "reason": "ok"},
          "trajectory_metrics": {"tool_calls_total": 2, "tool_errors": 0, "duplicate_tool_calls": 0},
          "turns": [{"question": "q", "answer": "a", "e2e_ttft_ms": 120.0, "model_ttft_ms": 90.0}]}
    t2 = dict(t1, rule_passed=False, passed=False, total_tokens=200, elapsed_sec=2.0,
              judge={"score": 6, "verdict": "partial", "reason": "miss"})
    agg = _aggregate_trials([t1, t2])
    assert agg["pass_at_k"] is True and agg["pass_hat_k"] is False and agg["judge"]["score"] == 8.0

    base = [dict(t1, rule_passed=True, passed=True, total_tokens=80)]
    diff = _compare_reports([agg], base)
    assert diff["rows"][0]["rule_change"] == "PASS → FAIL"
    gate = _evaluate_gate([agg], diff, min_pass_rate=0.5, fail_on_regression=True)
    assert gate["ok"] is False and gate["regressions"] == ["S01"]

    md = _render_markdown(
        "20261229-120000", "all", "deepseek-chat", "https://api.deepseek.com",
        [agg], judge_note="同源裁判", diff=diff, baseline_path=None, repeat=2, gate=gate,
    )
    assert "MailAgent MCP 测评报告" in md
    assert "pass@2" in md and "BLOCKED" in md and "首字时间（TTFT）" in md
