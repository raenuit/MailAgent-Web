import asyncio
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from mailagent_desktop.agent.loop import Answer
from mailagent_desktop.assistant import conversation, digest
from mailagent_desktop.assistant.models import ChatConversation, DigestSettings, ModelSettings
from mailagent_desktop.web.app import create_app
from mcp_helpers import ORIGIN

pytestmark = pytest.mark.anyio


def test_is_due_schedule_and_catchup_rules():
    row = DigestSettings(id=1, enabled=False, time_hhmm="09:00", catch_up=True, prompt=digest.DEFAULT_DIGEST_PROMPT)
    assert not digest.is_due(row, datetime(2026, 12, 30, 10, 0))

    row.enabled = True
    assert not digest.is_due(row, datetime(2026, 12, 30, 8, 59))
    assert digest.is_due(row, datetime(2026, 12, 30, 9, 0))
    assert digest.is_due(row, datetime(2026, 12, 30, 15, 30))

    row.last_run_date = "2026-12-30"
    assert not digest.is_due(row, datetime(2026, 12, 30, 15, 30))
    assert digest.is_due(row, datetime(2026, 12, 31, 9, 1))

    row.last_run_date = None
    row.catch_up = False
    assert digest.is_due(row, datetime(2026, 12, 30, 9, 1))
    assert not digest.is_due(row, datetime(2026, 12, 30, 9, 5))

    # 定时窗口固定为昨天 HH:MM ~ 今天 HH:MM；手动立即运行取最近 24 小时
    s_auto, e_auto = digest.compute_digest_window(datetime(2026, 12, 30, 14, 36), "09:00", manual=False)
    assert (s_auto.strftime("%Y-%m-%d %H:%M"), e_auto.strftime("%Y-%m-%d %H:%M")) == (
        "2026-12-29 09:00",
        "2026-12-30 09:00",
    )
    s_man, e_man = digest.compute_digest_window(datetime(2026, 12, 30, 14, 36), "09:00", manual=True)
    assert (s_man.strftime("%Y-%m-%d %H:%M"), e_man.strftime("%Y-%m-%d %H:%M")) == (
        "2026-12-29 14:36",
        "2026-12-30 14:36",
    )
    q = digest.format_digest_question(digest.DEFAULT_DIGEST_PROMPT, "2026-12-30", start_dt=s_auto, end_dt=e_auto)
    assert "2026-12-29 09:00 至 2026-12-30 09:00" in q
    assert "since=2026-12-28" in q


async def test_digest_api_scheduler_and_cleanup(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    calls: list[str] = []

    async with app.router.lifespan_context(app):
        # 停掉默认后台循环避免与测试时钟竞态
        await app.state.digest_scheduler.stop()

        async with app.state.sessions.begin() as db:
            db.add(ModelSettings(
                id=1, revision="rev-1", base_url="http://127.0.0.1:9999/v1", model="mock", key_ciphertext=b"",
            ))

        async def fake_runner(sessions, question, *, run, follow, skills=None, mcp_pool=None):
            calls.append(question)
            if "FAIL_NOW" in question:
                raise RuntimeError("模拟模型报错")
            from mailagent_desktop.assistant.mcp_service import MCPRunScope
            scope = MCPRunScope(sessions, "rev-1")
            await conversation.commit(sessions, scope, follow, question, "今天有 2 封新邮件。", run)
            return Answer("今天有 2 封新邮件。", 1, 0, "done")

        fixed_now = datetime(2026, 12, 30, 9, 5)
        scheduler = digest.DigestScheduler(app, runner=fake_runner, clock=lambda: fixed_now)
        app.state.digest_scheduler = scheduler

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            # 1. 默认关闭，09:00
            initial = (await client.get("/api/assistant/digest")).json()
            assert initial["enabled"] is False
            assert initial["time_hhmm"] == "09:00"
            assert initial["has_unread"] is False

            # 2. 非法时间 422
            bad = await client.put("/api/assistant/digest", json={
                "enabled": True, "time_hhmm": "25:99", "catch_up": True, "prompt": "查邮件",
            })
            assert bad.status_code == 422

            # 3. 保存有效设置
            saved = await client.put("/api/assistant/digest", json={
                "enabled": True,
                "time_hhmm": "09:00",
                "catch_up": True,
                "prompt": "汇总 {date} 新邮件",
            })
            assert saved.status_code == 200 and saved.json()["enabled"] is True

            # 4. 手动触发不占用今日定时 last_run_date
            manual_res = await scheduler.run_once(manual=True)
            assert manual_res["last_status"] == "ok"
            assert manual_res["last_run_date"] is None
            assert manual_res["has_unread"] is True
            assert calls[-1] == "汇总 2026-12-30 新邮件"
            cid = manual_res["last_conversation_id"]
            assert cid is not None

            async with app.state.sessions() as db:
                conv = await db.get(ChatConversation, cid)
                assert conv is not None and conv.title == "每日简报 · 2026-12-30"

            # 5. 已读清除未读红点
            seen = (await client.post("/api/assistant/digest/seen", json={"conversation_id": cid})).json()
            assert seen["has_unread"] is False

            # 6. 定时运行占用 last_run_date，同日不再重复触发
            assert await scheduler.tick() is True
            await scheduler._active_task
            after_auto = (await client.get("/api/assistant/digest")).json()
            assert after_auto["last_run_date"] == "2026-12-30"
            assert after_auto["has_unread"] is True
            assert await scheduler.tick() is False

            # 7. 失败时清理空会话并记录错误
            await client.put("/api/assistant/digest", json={
                "enabled": True, "time_hhmm": "09:00", "catch_up": True, "prompt": "FAIL_NOW {date}",
            })
            async with app.state.sessions() as db:
                before_cnt = await db.scalar(select(func.count()).select_from(ChatConversation))
            fail_res = await scheduler.run_once(manual=True)
            assert fail_res["last_status"] == "error" and "模拟模型报错" in fail_res["last_error"]
            async with app.state.sessions() as db:
                after_cnt = await db.scalar(select(func.count()).select_from(ChatConversation))
            assert after_cnt == before_cnt

        # 8. CSRF 检查
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as bare:
            assert (await bare.put("/api/assistant/digest", json={
                "enabled": False, "time_hhmm": "09:00", "catch_up": True, "prompt": "x",
            })).status_code == 403
            assert (await bare.post("/api/assistant/digest/run")).status_code == 403
