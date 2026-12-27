from datetime import UTC, datetime, timedelta

import httpx
import pytest

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.models import Email, EmailBody, EmailSyncState
from mailagent_desktop.web.app import create_app

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


@pytest.fixture
async def inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            yield client, app.state.sessions


def account(owner, status="active"):
    return EmailAccount(id=owner, provider="qq", email=f"{owner}@example.org",
                        account_key=str(owner), auth_type="app_password",
                        credential_ciphertext=b"test-only", status=status)


def state(owner, folder="INBOX"):
    return EmailSyncState(email_account_id=owner, folder=folder, uid_validity=2,
                          last_uid=21, oldest_uid=1, last_synced_at=NOW)


async def test_empty_and_invalid(inbox):
    client, _ = inbox
    assert (await client.get("/api/email-accounts")).json() == []
    response = await client.get("/api/emails")
    assert response.json() == {"total": 0, "page": 1, "page_size": 20, "items": []}
    assert response.headers["cache-control"] == "no-store"
    for query in ("page=0", "page=x", "page_size=0", "page_size=101", "account_id=-1",
                  "account_id=9223372036854775808"):
        assert (await client.get("/api/emails?" + query)).status_code == 422


async def test_pagination(inbox):
    client, sessions = inbox
    async with sessions.begin() as db:
        db.add(account(1))
        await db.flush()
        db.add(state(1))
        # 第一封最新，其余 20 封同一时刻到达，跨页按 ID 打破并列。
        for uid in range(1, 22):
            db.add(Email(id=uid, email_account_id=1, uid=uid, uid_validity=2,
                         sender="张三", subject=f"邀请 {uid}",
                         received_at=NOW if uid == 1 else NOW - timedelta(days=1)))

    first = (await client.get("/api/emails")).json()
    second = (await client.get("/api/emails?page=2")).json()
    assert first["total"] == second["total"] == 21
    assert [m["id"] for m in first["items"]] == [1, *range(21, 2, -1)]
    assert first["items"][0] == {
        "id": 1, "attachment_count": 0, "email_account_id": 1, "account_email": "1@example.org",
        "sender": "张三", "subject": "邀请 1", "received_at": "2026-12-10T10:00:00Z",
    }
    assert [m["id"] for m in second["items"]] == [2]
    assert (await client.get("/api/emails?page=3")).json() == {
        "page": 3, "page_size": 20, "total": 21, "items": [],
    }


async def test_current_inbox_only(inbox):
    client, sessions = inbox
    async with sessions.begin() as db:
        db.add_all([account(1, "paused"), account(2, "auth_required"), account(3)])
        await db.flush()
        db.add_all([state(1), state(2), state(1, "Sent")])
        for owner, folder, version in [(1, "INBOX", 2), (2, "INBOX", 2), (1, "INBOX", 1),
                                       (1, "Sent", 2), (3, "INBOX", 2)]:
            db.add(Email(email_account_id=owner, folder=folder, uid=1,
                         uid_validity=version, received_at=NOW))
    merged = (await client.get("/api/emails?page_size=1")).json()
    assert (await client.get("/api/email-accounts")).json() == [
        {"id": i, "email": f"{i}@example.org"} for i in (1, 2, 3)
    ]
    assert merged["total"] == 2 and len(merged["items"]) == 1
    single = (await client.get("/api/emails?account_id=1")).json()
    assert single["total"] == 1
    assert single["items"][0]["email_account_id"] == 1
    assert single["items"][0]["subject"] is None
    assert (await client.get("/api/emails?account_id=3")).json()["total"] == 0
    for mid in (1, 2):
        assert (await client.get(f"/api/emails/{mid}")).status_code == 200
    for mid in (3, 4, 5, 999):
        assert (await client.get(f"/api/emails/{mid}")).status_code == 404


async def test_detail_body_states(inbox):
    client, sessions = inbox
    cases = [
        ("ready", "你好\n\n原样保留 <b>纯文本</b>", None),
        ("empty", "", None),
        ("pending", None, None),
        ("failed", None, "too_large"),
        ("failed", None, "missing"),
        ("failed", None, "parse_error"),
    ]
    async with sessions.begin() as db:
        db.add(account(1))
        await db.flush()
        db.add(state(1))
        for mid, (_, body, error) in enumerate(cases, 1):
            db.add(Email(id=mid, uid=100 + mid, email_account_id=1, uid_validity=2,
                         recipients=["1@example.org", "同事 <team@example.org>"],
                         body_error=error, received_at=NOW))
            await db.flush()
            if body is not None:
                db.add(EmailBody(email_id=mid, body_text=body))

    items = (await client.get("/api/emails")).json()["items"]
    for mid, (status, body, error) in enumerate(cases, 1):
        response = await client.get(f"/api/emails/{mid}")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        summary = next(item for item in items if item["id"] == mid)
        assert "body_text" not in summary
        assert response.json() == {
            **summary, "recipients": ["1@example.org", "同事 <team@example.org>"],
            "body_status": status, "body_text": body, "body_error": error,
        }
    for invalid in ("0", "-1", "abc", "9223372036854775808"):
        assert (await client.get(f"/api/emails/{invalid}")).status_code == 422


async def test_demo_reopen(tmp_path, monkeypatch):
    import socket

    from scripts.seed_demo import MESSAGES, seed

    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    await seed(tmp_path / "mailagent.sqlite3")

    def forbid_network(*args, **kwargs):
        pytest.fail("离线重开和本地阅读不应发起网络连接")

    monkeypatch.setattr(socket.socket, "connect", forbid_network)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid_network)
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            assert (await client.get("/")).status_code == 200
            assert len((await client.get("/api/email-accounts")).json()) == 2
            items = (await client.get("/api/emails?page_size=100")).json()["items"]
            assert len(items) == len(MESSAGES) == 21
            for item, (sender, subject, body) in zip(items, MESSAGES, strict=True):
                detail = (await client.get(f"/api/emails/{item['id']}")).json()
                assert detail["sender"] == sender and detail["subject"] == subject
                assert detail["recipients"] == [item["account_email"]]
                assert detail["body_status"] == "ready"
                assert detail["body_text"] == body and body.strip()


async def test_search_local_scope_coverage_and_paging(inbox):
    client, sessions = inbox
    async with sessions.begin() as db:
        db.add_all([account(1), account(2, "auth_required")])
        await db.flush()
        db.add_all([state(1), state(2)])
        for mid, owner, subject, body in [
            (1, 1, "通知", "前文" * 150 + "报销额度 100%_A" + "尾" * 100),
            (2, 1, "报销通知", None),
            (3, 1, None, ""),
            (4, 2, None, "报销额度"),
            (5, 1, "旧报销记录", "报销额度"),
            (6, 1, "其他", None),
        ]:
            db.add(Email(id=mid, email_account_id=owner, uid=1 if owner == 2 else mid,
                         uid_validity=1 if mid == 5 else 2, subject=subject,
                         sender="Finance <Team@example.org>", received_at=NOW,
                         body_error="missing" if mid == 6 else None))
            await db.flush()
            if body is not None:
                db.add(EmailBody(email_id=mid, body_text=body))

    async def search(q, **params):
        response = await client.get("/api/emails", params=dict(q=q, **params))
        assert response.status_code == 200
        return response.json()

    merged = await search(" 报销 ")
    assert [r["id"] for r in merged["items"]] == [4, 2, 1]
    assert merged["coverage"] == [
        dict(account_id=1, email="1@example.org", status="active", checked=2, missing=2),
        dict(account_id=2, email="2@example.org", status="auth_required", checked=1, missing=0),
    ]
    assert merged["items"][1]["snippet"] is None
    for item in merged["items"]:
        detail = (await client.get(f"/api/emails/{item['id']}")).json()
        assert detail["email_account_id"] == item["email_account_id"]
        assert "body_text" not in item
    page = await search("报销额度", page_size=1, page=2)
    assert page["total"] == 2 and page["items"][0]["id"] == 1
    snippet = page["items"][0]["snippet"]
    assert "报销额度" in snippet and len(snippet) < 60
    single = await search("%_a", account_id=1, sender="TEAM@")
    assert single["total"] == 1 and len(single["coverage"]) == 1
    assert (await search("报销", sender="other"))["total"] == 0
    assert (await search("' OR 1=1 --"))["total"] == 0
    assert (await search("不存在", account_id=1))["coverage"][0]["missing"] == 2


async def test_search_local_calendar_day(inbox):
    client, sessions = inbox
    start = datetime(2026, 3, 8, 5, tzinfo=UTC)
    async with sessions.begin() as db:
        db.add(account(1))
        await db.flush()
        db.add(state(1))
        for i, delta in enumerate([-1, 0, 23 * 3600 - 1, 23 * 3600], 1):
            db.add(Email(id=i, email_account_id=1, uid=i, uid_validity=2, sender="小林",
                         received_at=start + timedelta(seconds=delta)))
    params = {"start": "2026-03-08T00:00:00-05:00", "end": "2026-03-09T00:00:00-04:00", "sender": "林"}
    result = (await client.get("/api/emails", params=params)).json()
    assert [m["id"] for m in result["items"]] == [3, 2]
    for bad in ({"start": params["end"], "end": params["start"]}, {"start": "2026-03-08"},
                {"sender": "a" * 255}, {"q": "x" * 121}):
        assert (await client.get("/api/emails", params=bad)).status_code == 422


async def test_search_snapshot_pages_refresh_and_removal(inbox):
    from sqlalchemy import event

    client, sessions = inbox
    async with sessions.begin() as db:
        db.add_all([account(1), account(2)])
        await db.flush()
        db.add_all([state(1), state(2)])
        for mid in range(1, 66):
            db.add(Email(id=mid, uid=mid, email_account_id=1, uid_validity=2, received_at=NOW))
        await db.flush()
        db.add_all(EmailBody(email_id=i, body_text=f"正文关键词 {i}") for i in range(1, 66))

    sql = []
    engine = sessions.kw["bind"].sync_engine

    @event.listens_for(engine, "before_cursor_execute")
    def trace(conn, cursor, statement, params, context, many):
        sql.append(statement)

    async def search(**params):
        response = await client.get("/api/emails", params=params)
        assert response.status_code == 200
        return response.json()

    first = await search(q="关键词")
    token = first["search_id"]
    assert first["total"] == 65
    assert sum("instr(lower(emails.subject)" in s for s in sql) == 1
    assert "search_id" not in await search(sender="test")
    original = [item["id"] for item in first["items"]]
    async with sessions.begin() as db:
        db.add(Email(id=66, uid=66, email_account_id=1, uid_validity=2,
                     subject="关键词", received_at=NOW + timedelta(days=1)))
    sql.clear()
    for page in (2, 3, 4):
        result = await search(search_id=token, page=page)
        assert result["search_id"] == token and result["coverage"] == first["coverage"]
        assert result["total"] == 65
        assert all(r["snippet"] == f"正文关键词 {r['id']}" for r in result["items"])
        original.extend(r["id"] for r in result["items"])
    assert original == list(range(65, 0, -1))
    assert not any("instr(lower(emails.subject)" in s or "GROUP BY" in s for s in sql)
    assert sum("emails.id IN (" in s for s in sql) == 3
    assert (await search(search_id=token, page=5))["items"] == []
    assert (await client.get("/api/emails", params=dict(search_id=token, account_id=2))).status_code == 422
    fresh = await search(q="关键词")
    assert fresh["total"] == 66 and fresh["search_id"] != token
    other = await search(q="关键词", account_id=2)
    response = await client.delete("/api/email-accounts/1", headers={
        "Origin": "http://127.0.0.1:8765", "X-MailAgent": "desktop"})
    assert response.status_code == 200
    assert (await client.get("/api/emails", params={"search_id": token})).status_code == 410
    assert (await search(search_id=other["search_id"]))["total"] == 0


async def test_search_version_and_oversize(inbox, monkeypatch):
    from sqlalchemy import update
    client, sessions = inbox
    async with sessions.begin() as db:
        db.add(account(1))
        await db.flush()
        db.add(state(1))
        for mid in range(1, 5):
            db.add(Email(id=mid, uid=mid, email_account_id=1, uid_validity=2,
                         subject="测试" if mid > 1 else "测试小", received_at=NOW))
    url = "/api/emails"
    with monkeypatch.context() as patch:
        # 对当前实例临时收紧总容量。
        patch.setattr(client._transport.app.state.search_cache, "max_ids", 2)
        result = (await client.get(url, params=dict(q="测试", page_size=2, page=2))).json()
        assert "search_id" not in result and result["total"] == 4
        assert [r["id"] for r in result["items"]] == [2, 1]
    result = (await client.get(url, params=dict(q="测试小"))).json()
    async with sessions.begin() as db:
        await db.execute(update(EmailSyncState).values(uid_validity=3))
    response = await client.get(url, params={"search_id": result["search_id"]})
    assert response.status_code == 410


async def test_cache_eviction():
    import asyncio
    from mailagent_desktop.emails.search_cache import SearchCache, SearchSnapshot

    def entry(*ids):
        return SearchSnapshot(ids, "测试", (), {})

    cache = SearchCache(max_entries=2, max_ids=3)
    a, b = cache.put(entry(1)), cache.put(entry(2))
    assert cache.get(a)
    c = cache.put(entry(3))
    assert cache.get(b) is None and cache.get(a)
    d = cache.put(entry(4, 5, 6))
    assert cache.get(a) is None and cache.get(c) is None and cache.get(d)
    cache.clear()
    assert cache.get(d) is None
    cache = SearchCache(ttl=0.01)
    expired = cache.put(entry(7))
    await asyncio.sleep(0.03)
    assert cache.get(expired) is None


async def test_search_page_across_stream_batches(inbox):
    from sqlalchemy import insert
    client, sessions = inbox
    async with sessions.begin() as db:
        db.add(account(1))
        await db.flush()
        db.add(state(1))
        await db.execute(insert(Email), [
            dict(email_account_id=1, uid_validity=2, id=i, uid=i, subject="通知", received_at=NOW)
            for i in range(1, 2061)
        ])
    response = await client.get("/api/emails", params=dict(q="通知", page=103))
    result = response.json()
    assert result["total"] == 2060
    assert [m["id"] for m in result["items"]] == list(range(20, 0, -1))
    response = await client.get("/api/emails", params=dict(search_id=result["search_id"], page=1))
    assert response.json()["items"][0]["id"] == 2060
