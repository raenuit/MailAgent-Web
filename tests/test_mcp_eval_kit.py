import json

import pytest

from scripts.mcp_eval_server import FakeMailStore, build_eval_bridge, seed_eval_db
from scripts.run_eval import load_tasks, run_suite, validate_tasks

pytestmark = pytest.mark.anyio


def test_eval_tasks_migrated_and_no_legacy_tools():
    tasks = load_tasks("all")
    validate_tasks(tasks)
    assert len(tasks) == 45
    suites = {t["suite"] for t in tasks}
    assert suites == {"short", "long", "memory", "mcp"}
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

    # 批量读取多封正文且强制 mark_as_read=False
    content = json.loads((await bridge.call_tool(
        "get_emails_content",
        json.dumps({"account_name": "career", "email_ids": ids[:3], "mark_as_read": True}),
    )).content)
    assert len(content["emails"]) == 3
    assert store.tool_calls[-1]["arguments"]["mark_as_read"] is False

    # 保存草稿 → 手改 → 用旧 revision 覆盖应冲突 → 读取新 revision 更新成功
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
    import sqlite3

    db_path = tmp_path / "mailagent_mcp.sqlite3"
    info = await seed_eval_db(db_path)
    assert len(info) == 6
    con = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables - {"sqlite_sequence"} == {
            "model_settings", "chat_conversations", "chat_turns",
            "chat_context_state", "chat_context_items", "memories", "memory_settings",
        }
        assert con.execute("SELECT count(*) FROM chat_conversations").fetchone()[0] == 6
    finally:
        con.close()


async def test_run_eval_dry_run_passes_all_mcp_tasks():
    summary = await run_suite(suite="all", live=False)
    assert summary["validated_total"] == 45
    assert summary["executed_total"] == 4
    assert summary["passed"] == 4 and summary["failed"] == 0
