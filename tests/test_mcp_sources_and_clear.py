import json
from pathlib import Path

import httpx
import pytest
from mcp import types
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.context_manager import ContextManager
from mailagent_desktop.assistant.history import HistoryScope, conversation_page, save_turn
from mailagent_desktop.assistant.mcp_client import CALL_TOOL_NAME, HUMAN_PRIVILEGED_TOOLS, allowed_tool_names
from mailagent_desktop.assistant.mcp_sources import extract_drafts_from_items, extract_sources_from_items
from mailagent_desktop.assistant.models import ChatContextItem, ChatContextState, ChatConversation, ModelSettings
from mailagent_desktop.storage.database import create_engine, init_database
from mailagent_desktop.web.app import create_app
from mcp_helpers import ORIGIN, make_fake_bridge

pytestmark = pytest.mark.anyio


def test_extract_sources_unwraps_call_mcp_tool_and_dedups():
    rows = [
        ("assistant", None, None, json.dumps({
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "tc1",
                    "function": {
                        "name": CALL_TOOL_NAME,
                        "arguments": json.dumps({
                            "name": "list_emails_metadata",
                            "arguments": {"account_name": "qq", "mailbox": "INBOX"},
                        }),
                    },
                },
                {
                    "id": "tc2",
                    "function": {
                        "name": CALL_TOOL_NAME,
                        "arguments": json.dumps({
                            "name": "get_emails_content",
                            "arguments": {"account_name": "qq", "email_ids": ["10"]},
                        }),
                    },
                },
            ],
        })),
        ("tool", CALL_TOOL_NAME, "tc1", json.dumps({
            "role": "tool",
            "tool_call_id": "tc1",
            "content": json.dumps({
                "mailbox": "INBOX",
                "emails": [
                    {"email_id": "10", "subject": "测试主题一", "sender": "a@test.com", "date": "2026-12-29T10:00:00Z"},
                    {"email_id": "11", "subject": "测试主题二", "sender": "b@test.com", "date": "2026-12-28T10:00:00Z"},
                ],
            }),
        })),
        ("tool", CALL_TOOL_NAME, "tc2", json.dumps({
            "role": "tool",
            "tool_call_id": "tc2",
            "content": json.dumps({
                "mailbox": "INBOX",
                "emails": [
                    {"email_id": "10", "subject": "测试主题一", "sender": "a@test.com", "date": "2026-12-29T10:00:00Z", "body": "SECRET BODY"},
                ],
            }),
        })),
    ]
    sources = extract_sources_from_items(rows)
    assert len(sources) == 2
    assert sources[0]["email_id"] == "10" and sources[0]["account_name"] == "qq"
    assert sources[0]["mailbox"] == "INBOX"
    assert "body" not in sources[0]
    assert sources[1]["email_id"] == "11"


def test_extract_sources_keeps_short_and_empty_subjects():
    rows = [
        ("assistant", None, None, json.dumps({
            "role": "assistant",
            "tool_calls": [{
                "id": "tc1",
                "function": {
                    "name": CALL_TOOL_NAME,
                    "arguments": json.dumps({
                        "name": "list_emails_metadata",
                        "arguments": {"account_name": "qq", "mailbox": "INBOX"},
                    }),
                },
            }],
        })),
        ("tool", CALL_TOOL_NAME, "tc1", json.dumps({
            "role": "tool",
            "tool_call_id": "tc1",
            "content": json.dumps({
                "mailbox": "INBOX",
                "emails": [
                    {"email_id": "1", "subject": "ji", "sender": "a@test.com", "date": "2026-12-15T05:57:37Z"},
                    {"email_id": "2", "subject": "", "sender": "a@test.com", "date": "2025-08-30T01:00:00Z"},
                    {"email_id": "3", "subject": None, "sender": "a@test.com", "date": "2025-08-29T01:00:00Z"},
                ],
            }),
        })),
    ]
    sources = extract_sources_from_items(rows)
    assert [(s["email_id"], s["subject"]) for s in sources] == [
        ("1", "ji"),
        ("2", ""),
        ("3", ""),
    ]


async def test_logical_clear_preserves_raw_payload_and_history_sources(tmp_path: Path):
    db_path = tmp_path / "mailagent_mcp.sqlite3"
    init_database(db_path)
    engine = create_engine(db_path)
    try:
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        conv_id = "c" * 32
        async with sessions.begin() as db:
            db.add(ModelSettings(id=1, revision="r1", base_url="http://127.0.0.1:9999/v1", model="mock", key_ciphertext=b""))
            db.add(ChatConversation(id=conv_id, title="测试逻辑清理", confirmed_base_url="http://127.0.0.1:9999/v1"))

        raw_list_json_padded = json.dumps({
            "mailbox": "INBOX",
            "emails": [{"email_id": "42", "subject": "重要面试通知邮件", "sender": "hr@test.com", "date": "2026-12-29T08:00:00Z"}],
            "pad": "x" * 600,
        }, ensure_ascii=False)
        turn_items = [
            {
                "role": "assistant",
                "tool_name": None,
                "tool_call_id": None,
                "payload": {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": CALL_TOOL_NAME,
                            "arguments": json.dumps({"name": "list_emails_metadata", "arguments": {"account_name": "qq", "mailbox": "INBOX"}}),
                        },
                    }],
                },
            },
            {
                "role": "tool",
                "tool_name": CALL_TOOL_NAME,
                "tool_call_id": "call_1",
                "payload": {"role": "tool", "tool_call_id": "call_1", "content": raw_list_json_padded},
            },
            {
                "role": "assistant",
                "tool_name": None,
                "tool_call_id": None,
                "payload": {"role": "assistant", "content": "收到：重要面试通知邮件"},
            },
        ]
        scope = HistoryScope("r1")
        # 与真实运行路径一致：首轮先调用 ContextManager.load 初始化空 state。
        await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=None)
        t1_id = await save_turn(
            sessions, scope, conv_id,
            request_id="req1", expected_last_turn_id=None,
            question="有哪些面试邮件？", answer="找到：重要面试通知邮件",
            context_write=dict(expected_generation=0, question_text="有哪些面试邮件？", turn_items=turn_items),
        )
        # 第二轮把第一轮 seq=3 的工具结果标为逻辑清理（模拟 64K 清理）
        await save_turn(
            sessions, scope, conv_id,
            request_id="req2", expected_last_turn_id=t1_id,
            question="继续", answer="好的",
            context_write=dict(
                expected_generation=0,
                question_text="继续",
                turn_items=[{"role": "assistant", "tool_name": None, "tool_call_id": None, "payload": {"role": "assistant", "content": "好的"}}],
                cleared_seqs={3},
                cleared_tool_ids={"call_1"},
            ),
        )

        # 1. SQLite 里原始 payload_json 完整保留（未被覆盖成 [cleared]），仅 is_cleared=True
        async with sessions() as db:
            row = await db.get(ChatContextItem, (conv_id, 3))
            assert row.is_cleared is True
            assert "重要面试通知邮件" in row.payload_json
            assert "[cleared]" not in row.payload_json
            state = await db.get(ChatContextState, conv_id)
            assert "call_1" in json.loads(state.cleared_tool_ids_json)

        # 2. ContextManager.load 装填给大模型时，逻辑占位成 [cleared] 并标记 sticky
        loaded = await ContextManager.load(sessions, scope, conv_id, compact=True, expected_last_turn_id=t1_id + 1)
        assert loaded.messages[2]["content"].startswith("[cleared]")
        assert 2 in loaded.sticky_indices

        # 3. 翻历史页面时，依然能从原始 payload_json 提取出 [✉] 来源元信息！
        page = await conversation_page(sessions, conv_id)
        t1_view = next(t for t in page["turns"] if t["id"] == t1_id)
        assert len(t1_view["sources"]) == 1
        assert t1_view["sources"][0]["subject"] == "重要面试通知邮件"
        assert t1_view["sources"][0]["email_id"] == "42"
    finally:
        await engine.dispose()


async def test_mcp_email_preview_endpoint(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        async def handler(name, args):
            if args.get("email_ids") == ["missing"]:
                return types.CallToolResult(content=[types.TextContent(type="text", text='{"mailbox":"INBOX","emails":[]}')])
            return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                "mailbox": "INBOX",
                "emails": [{
                    "email_id": "9",
                    "subject": "预览测试信",
                    "sender": "sender@test.com",
                    "to": ["me@test.com"],
                    "cc": [],
                    "date": "2026-12-30T01:00:00Z",
                    "body": "这是正文内容",
                    "attachments": [{"filename": "plan.pdf", "size": 2048}],
                }],
            }, ensure_ascii=False))])

        bridge = make_fake_bridge(("get_emails_content",), handler=handler)

        async def _fake_get_bridge(_cfg=None):
            return bridge

        app.state.mcp_pool.get_bridge = _fake_get_bridge

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            r = await client.post("/api/assistant/mcp-email", json={
                "account_name": "qq",
                "email_id": "9",
                "mailbox": "INBOX",
                "mailbox_role": "inbox",
            })
            assert r.status_code == 200
            data = r.json()
            assert data["subject"] == "预览测试信"
            assert data["body"] == "这是正文内容"
            assert data["attachments"] == [{"name": "plan.pdf", "size": 2048}]
            # 强制 mark_as_read=False 且不把 mailbox 与 mailbox_role 同时下发
            sent_name, sent_args = bridge.session.calls[-1]
            assert sent_name == "get_emails_content"
            assert sent_args["mark_as_read"] is False
            assert "mailbox" in sent_args and "mailbox_role" not in sent_args

            nf = await client.post("/api/assistant/mcp-email", json={"account_name": "qq", "email_id": "missing"})
            assert nf.status_code == 404

        # CSRF 校验：缺请求头拒绝
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as bare:
            denied = await bare.post("/api/assistant/mcp-email", json={"account_name": "qq", "email_id": "9"})
            assert denied.status_code == 403


def test_extract_drafts_keeps_latest_revision_and_ignores_failed():
    rows = [
        ("assistant", None, None, json.dumps({
            "role": "assistant",
            "tool_calls": [
                {"id": "d1", "function": {"name": CALL_TOOL_NAME, "arguments": json.dumps({
                    "name": "save_draft",
                    "arguments": {"account_name": "qq", "subject": "初稿", "to": ["hr@test.com"]},
                })}},
                {"id": "d2", "function": {"name": CALL_TOOL_NAME, "arguments": json.dumps({
                    "name": "update_draft",
                    "arguments": {"account_name": "qq", "email_id": "77", "expected_revision": "rev1", "subject": "终稿"},
                })}},
                {"id": "d3", "function": {"name": CALL_TOOL_NAME, "arguments": json.dumps({
                    "name": "save_draft",
                    "arguments": {"account_name": "qq", "subject": "失败草稿"},
                })}},
            ],
        })),
        ("tool", CALL_TOOL_NAME, "d1", json.dumps({
            "role": "tool", "tool_call_id": "d1",
            "content": json.dumps({"status": "saved", "mailbox": "Drafts", "email_id": "77", "revision": "rev1", "subject": "初稿", "to": ["hr@test.com"]}),
        })),
        ("tool", CALL_TOOL_NAME, "d2", json.dumps({
            "role": "tool", "tool_call_id": "d2",
            "content": json.dumps({"status": "saved", "mailbox": "Drafts", "email_id": "77", "revision": "rev2", "subject": "终稿", "to": ["hr@test.com"]}),
        })),
        ("tool", CALL_TOOL_NAME, "d3", json.dumps({
            "role": "tool", "tool_call_id": "d3",
            "content": json.dumps({"status": "failed", "email_id": "88", "revision": "rev0"}),
        })),
    ]
    drafts = extract_drafts_from_items(rows)
    assert len(drafts) == 1
    assert drafts[0]["email_id"] == "77"
    assert drafts[0]["revision"] == "rev2"
    assert drafts[0]["subject"] == "终稿"


async def test_privileged_channel_separation_and_hitl_send_delete_endpoints(tmp_path: Path, monkeypatch):
    # 默认 AI 白名单绝不包含 send_draft 或 delete_emails
    assert not (allowed_tool_names() & HUMAN_PRIVILEGED_TOOLS)
    bridge = make_fake_bridge(("get_emails_content", "save_draft", "send_draft", "delete_emails", "email_command"))
    assert "send_draft" not in bridge.tool_names
    assert "delete_emails" not in bridge.tool_names
    with pytest.raises(ToolError, match="特权白名单"):
        await bridge.call_privileged("email_command", {})
    with pytest.raises(ToolError, match="特权白名单"):
        await bridge.call_privileged("send_email", {})

    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        async def handler(name, args):
            if name == "get_emails_content":
                if args.get("email_ids") == ["gone"]:
                    return types.CallToolResult(content=[types.TextContent(type="text", text='{"mailbox":"Drafts","emails":[]}')])
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                    "mailbox": "Drafts",
                    "emails": [{
                        "email_id": "77",
                        "revision": "rev-latest",
                        "subject": "待发草稿",
                        "to": ["alice@test.com"],
                        "cc": [],
                        "bcc": [],
                        "body": "你好 Alice",
                        "attachments": [],
                    }],
                }, ensure_ascii=False))])
            if name == "send_draft":
                if args.get("expected_revision") == "stale":
                    return types.CallToolResult(content=[types.TextContent(type="text", text="DraftConflictError: 版本冲突")], is_error=True)
                return types.CallToolResult(content=[types.TextContent(type="text", text='{"status":"sent"}')])
            if name == "delete_emails":
                if args.get("email_ids") == ["partial"]:
                    return types.CallToolResult(content=[types.TextContent(type="text", text="Delete result [partial=failed]")])
                return types.CallToolResult(content=[types.TextContent(type="text", text="Successfully deleted 1 email(s)")])
            raise AssertionError(name)

        live_bridge = make_fake_bridge(("get_emails_content", "send_draft", "delete_emails"), handler=handler)

        async def _fake_get_bridge(_cfg=None):
            return live_bridge

        app.state.mcp_pool.get_bridge = _fake_get_bridge

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            # 1. Draft preview
            p = await client.post("/api/assistant/mcp-draft/preview", json={"account_name": "qq", "email_id": "77"})
            assert p.status_code == 200
            assert p.json()["revision"] == "rev-latest"
            assert live_bridge.session.calls[-1][1]["mailbox_role"] == "drafts"
            assert live_bridge.session.calls[-1][1]["mark_as_read"] is False

            assert (await client.post("/api/assistant/mcp-draft/preview", json={"account_name": "qq", "email_id": "gone"})).status_code == 404

            # 2. Draft send conflict -> 409; matching revision -> 200
            conflict = await client.post("/api/assistant/mcp-draft/send", json={
                "account_name": "qq", "email_id": "77", "expected_revision": "stale",
            })
            assert conflict.status_code == 409
            ok_send = await client.post("/api/assistant/mcp-draft/send", json={
                "account_name": "qq", "email_id": "77", "expected_revision": "rev-latest",
            })
            assert ok_send.status_code == 200 and ok_send.json()["sent"] is True

            # 3. Delete email: partial -> 502; full -> 200
            part = await client.post("/api/assistant/mcp-email/delete", json={
                "account_name": "qq", "email_id": "partial", "mailbox": "INBOX",
            })
            assert part.status_code == 502
            ok_del = await client.post("/api/assistant/mcp-email/delete", json={
                "account_name": "qq", "email_id": "9", "mailbox": "INBOX",
            })
            assert ok_del.status_code == 200 and ok_del.json()["deleted"] is True

        # CSRF checks on both privileged routes
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as bare:
            assert (await bare.post("/api/assistant/mcp-draft/send", json={
                "account_name": "qq", "email_id": "77", "expected_revision": "rev-latest",
            })).status_code == 403
            assert (await bare.post("/api/assistant/mcp-email/delete", json={
                "account_name": "qq", "email_id": "9", "mailbox": "INBOX",
            })).status_code == 403


async def test_draft_attachment_upload_remove_and_cleanup(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    seen_staged_paths: list[Path] = []
    current_attachments: list[dict] = []

    async with app.router.lifespan_context(app):
        async def handler(name, args):
            if name == "update_draft":
                if args.get("add_attachments"):
                    p = Path(args["add_attachments"][0])
                    seen_staged_paths.append(p)
                    assert p.exists()
                    assert p.read_bytes() == b"hello attachment"
                    if args.get("expected_revision") == "stale":
                        return types.CallToolResult(
                            content=[types.TextContent(type="text", text="DraftConflictError: conflict")],
                            is_error=True,
                        )
                    current_attachments.clear()
                    current_attachments.append({"attachment_id": "outer:1", "filename": p.name})
                    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                        "status": "succeeded",
                        "mailbox": "Drafts",
                        "email_id": "78",
                        "message_id": "<m@test>",
                        "revision": "rev-2",
                        "reconciliation_needed": False,
                    }))])
                if args.get("remove_attachment_ids"):
                    assert args["remove_attachment_ids"] == ["outer:1"]
                    current_attachments.clear()
                    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                        "status": "succeeded",
                        "mailbox": "Drafts",
                        "email_id": "79",
                        "message_id": "<m@test>",
                        "revision": "rev-3",
                        "reconciliation_needed": False,
                    }))])
            if name == "get_emails_content":
                assert args.get("include_attachment_details") is True
                eid = args["email_ids"][0]
                rev = {"77": "rev-1", "78": "rev-2", "79": "rev-3"}.get(eid, "rev-1")
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                    "mailbox": "Drafts",
                    "emails": [{
                        "email_id": eid,
                        "revision": rev,
                        "subject": "带附件草稿",
                        "to": ["alice@test.com"],
                        "cc": [],
                        "bcc": [],
                        "body": "请查收",
                        "attachments": [{"filename": a["filename"], "size": 16} for a in current_attachments],
                        "attachment_details": list(current_attachments),
                    }],
                }, ensure_ascii=False))])
            raise AssertionError(name)

        live_bridge = make_fake_bridge(("get_emails_content", "update_draft"), handler=handler)

        async def _fake_get_bridge(_cfg=None):
            return live_bridge

        app.state.mcp_pool.get_bridge = _fake_get_bridge
        upload_root = tmp_path / "draft_uploads"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            # 上传成功：路径穿越文件名被清洗，返回新 email_id/revision 与 outer:1，且临时文件已清理
            up = await client.post(
                "/api/assistant/mcp-draft/attachments",
                data={"account_name": "qq", "email_id": "77", "expected_revision": "rev-1"},
                files={"file": ("..\\evil:name?.txt", b"hello attachment", "text/plain")},
            )
            assert up.status_code == 200
            body = up.json()
            assert body["email_id"] == "78" and body["revision"] == "rev-2"
            assert body["attachments"] == [{"id": "outer:1", "name": "evil_name_.txt", "size": 16}]
            assert seen_staged_paths[-1].name == "evil_name_.txt"
            assert not seen_staged_paths[-1].exists()
            assert list(upload_root.iterdir()) == []

            # 冲突 -> 409，同样清理临时文件
            conflict = await client.post(
                "/api/assistant/mcp-draft/attachments",
                data={"account_name": "qq", "email_id": "77", "expected_revision": "stale"},
                files={"file": ("a.txt", b"hello attachment", "text/plain")},
            )
            assert conflict.status_code == 409
            assert list(upload_root.iterdir()) == []

            # 移除附件：返回 email_id=79 / rev-3，附件清空
            bad_rm = await client.post("/api/assistant/mcp-draft/attachments/remove", json={
                "account_name": "qq", "email_id": "78", "expected_revision": "rev-2", "attachment_id": "bad-id",
            })
            assert bad_rm.status_code == 422
            rm = await client.post("/api/assistant/mcp-draft/attachments/remove", json={
                "account_name": "qq", "email_id": "78", "expected_revision": "rev-2", "attachment_id": "outer:1",
            })
            assert rm.status_code == 200
            assert rm.json()["email_id"] == "79" and rm.json()["revision"] == "rev-3"
            assert rm.json()["attachments"] == []

        # CSRF 校验
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as bare:
            assert (await bare.post(
                "/api/assistant/mcp-draft/attachments",
                data={"account_name": "qq", "email_id": "77", "expected_revision": "rev-1"},
                files={"file": ("a.txt", b"x", "text/plain")},
            )).status_code == 403
            assert (await bare.post("/api/assistant/mcp-draft/attachments/remove", json={
                "account_name": "qq", "email_id": "78", "expected_revision": "rev-2", "attachment_id": "outer:1",
            })).status_code == 403

        # 安全校验失败文案不再误报为「未放行目录」
        from mailagent_desktop.assistant.router import _draft_tool_error
        err_acl = _draft_tool_error(ToolError("Local attachment could not be opened safely"))
        assert err_acl.status_code == 502 and "安全校验" in err_acl.detail
        err_pol = _draft_tool_error(ToolError("Local attachment path is outside the allowed source directories"))
        assert err_pol.status_code == 502 and "未放行" in err_pol.detail


async def test_draft_attachment_resolves_null_email_id_by_message_id(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        async def handler(name, args):
            if name == "update_draft":
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                    "status": "succeeded",
                    "mailbox": "Drafts",
                    "email_id": None,
                    "message_id": "<qq-new@qq.com>",
                    "revision": None,
                    "cleanup_status": "skipped_unverified",
                    "reconciliation_needed": True,
                }))])
            if name == "list_emails_metadata":
                assert args["mailbox"] == "Drafts"
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                    "mailbox": "Drafts",
                    "emails": [
                        {"email_id": "72", "message_id": "<other@qq.com>"},
                        {"email_id": "73", "message_id": "<qq-new@qq.com>"},
                    ],
                }))])
            if name == "get_emails_content":
                assert args["email_ids"] == ["73"]
                assert args["include_attachment_details"] is True
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({
                    "mailbox": "Drafts",
                    "emails": [{
                        "email_id": "73",
                        "revision": "rev-73",
                        "subject": "QQ草稿",
                        "to": ["alice@test.com"],
                        "cc": [],
                        "bcc": [],
                        "body": "hi",
                        "attachments": ["讲稿.md"],
                        "attachment_details": [{"attachment_id": "outer:1", "filename": "讲稿.md"}],
                    }],
                }, ensure_ascii=False))])
            raise AssertionError(name)

        live_bridge = make_fake_bridge(("update_draft", "list_emails_metadata", "get_emails_content"), handler=handler)

        async def _fake_get_bridge(_cfg=None):
            return live_bridge

        app.state.mcp_pool.get_bridge = _fake_get_bridge
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            resp = await client.post(
                "/api/assistant/mcp-draft/attachments",
                data={"account_name": "qq", "email_id": "67", "expected_revision": "rev-67"},
                files={"file": ("讲稿.md", b"# notes", "text/markdown")},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["email_id"] == "73"
            assert data["revision"] == "rev-73"
            assert data["attachments"] == [{"id": "outer:1", "name": "讲稿.md", "size": None}]
