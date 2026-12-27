import asyncio
import os
import threading
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text

from mailagent_desktop.email_accounts.credentials import set_credential
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.adapters.base import MailboxChanged, ProviderUnavailable
from mailagent_desktop.emails.models import Email, EmailSyncState
from mailagent_desktop.emails.reply import prepare_reply
from mailagent_desktop.emails.sync import SyncConflict
from mailagent_desktop.web.app import create_app

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")]
URL = "/api/email-accounts/1/sync"
ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
async def inbox(tmp_path, monkeypatch, imap_client):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    server = SimpleNamespace(headers="", searches=[], ids=list(range(2, 92, 2)), version=7, batches=[], fail=0, bodies=[], fail_body=0, raw={}, files="", downloads=0)
    box = imap_client.return_value.__enter__.return_value
    box.select.side_effect = lambda *a, **kw: ("OK", [str(len(server.ids)).encode()])
    box.response.side_effect = lambda name: (name, [str(server.version).encode() if name == "UIDVALIDITY" else None])

    def command(op, ids, query, *args):
        if op == "SEARCH":
            server.searches.append((query, *args))
            if query == "UID":
                first = int(args[0].split(":")[0])
                # IMAP 范围起点超过最大 UID 时仍可能返回最后一封。
                found = [n for n in server.ids if n >= first] or server.ids[-1:]
                return "OK", [" ".join(map(str, found)).encode()]
            start, end = map(int, query.split(":"))
            return "OK", [" ".join(map(str, server.ids[start-1:end])).encode()]
        if query == "(UID BODYSTRUCTURE)":
            uid = int(ids)
            server.bodies.append(uid)
            if len(server.bodies) == server.fail_body:
                raise TimeoutError("not public")
            raw = server.raw.get(uid, f"Body {uid}".encode())
            if raw is None:
                return "OK", [None]
            subtype = "HTML" if raw.startswith(b"<") else "PLAIN"
            node = f'("TEXT" "{subtype}" ("CHARSET" "utf-8") NIL NIL "8BIT" {len(raw)} 1)'
            if server.files:
                node = f'({node}{server.files} "MIXED")'
            return "OK", [f"1 (UID {uid} BODYSTRUCTURE {node})".encode()]
        if "BODY.PEEK[1]" in query:
            raw = server.raw.get(int(ids), f"Body {ids}".encode())
            return "OK", [(f"1 (UID {ids} BODY[1]<0>".encode(), raw), b")"]
        if "BODY.PEEK[2]" in query:
            server.downloads += 1
            return "OK", [(f"1 (UID {ids} BODY[2]<0>".encode(), b"SGVsbG8="), b")"]
        assert op == "FETCH" and "BODY.PEEK[HEADER.FIELDS" in query
        assert "REPLY-TO MESSAGE-ID IN-REPLY-TO REFERENCES" in query
        batch = list(map(int, ids.split(",")))
        server.batches.append(batch)
        if len(server.batches) == server.fail:
            raise TimeoutError("not public")
        return "OK", [(f'1 (UID {uid} INTERNALDATE "12-Dec-2026 01:30:00 +0800"'.encode(),
                       f"Subject: {uid}\r\n{server.headers}\r\n".encode()) for uid in reversed(batch)]

    box.uid.side_effect = command
    async with app.router.lifespan_context(app):
        async with app.state.sessions.begin() as db:
            account = EmailAccount(provider="qq", email="12345@qq.com", account_key="12345@qq.com",
                                   auth_type="app_password")
            await set_credential(db, account, SecretStr("fake"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}) as client:
            yield client, app, server


def sync_counts(response, mode):
    result = response.json()
    assert result.pop("mode") == mode
    elapsed = result.pop("elapsed_ms")
    assert isinstance(elapsed, int) and elapsed >= 0
    return result


async def test_sync_timing(inbox, imap_client, monkeypatch, caplog):
    client, _, server = inbox
    server.ids = [1]
    now = 0.0

    def login(*args):
        nonlocal now
        now += 0.25

    monkeypatch.setattr("mailagent_desktop.sync_timing.perf_counter", lambda: now)
    imap_client.return_value.__enter__.return_value.login.side_effect = login
    caplog.set_level("INFO", logger="uvicorn.error.mailagent.sync")
    for mode, ms in [("full", 500), ("incremental", 250)]:
        result = (await client.post(URL)).json()
        assert (result["mode"], result["elapsed_ms"]) == (mode, ms)
        line = caplog.messages[-1]
        assert f"IMAP 连接及登录 {ms / 1000:.3f}s" in line
        assert "断开连接" in line and "查询待处理正文" in line
        assert ("保存正文及附件信息" in line) == (mode == "full")
        assert "12345@qq.com" not in line and "fake" not in line


async def test_all_headers_and_repeat(inbox, imap_client):
    client, app, server = inbox
    assert sync_counts(await client.post(URL), "full") == {"total": 45, "added": 45, "saved": 45, "failed": 0}
    assert server.batches == [server.ids[-20:], server.ids[5:25], server.ids[:5]]
    assert imap_client.call_count == 2
    assert server.bodies == server.ids[::-1]
    imap_client.return_value.__enter__.return_value.select.assert_called_with("INBOX", readonly=True)
    assert sync_counts(await client.post(URL), "incremental") == {"total": 45, "added": 0, "saved": 0, "failed": 0}
    assert imap_client.call_count == 3 and len(server.bodies) == 45
    assert len(server.batches) == 3
    assert (await client.get("/api/emails?page=3")).json()["total"] == 45
    assert (await client.get("/api/emails/1")).json()["body_status"] == "ready"
    async with app.state.sessions() as db:
        state = await db.scalar(select(EmailSyncState))
        assert (state.oldest_uid, state.last_uid) == (2, 90)


async def test_resume_after_network_failure(inbox):
    client, app, server = inbox
    server.fail = 2
    response = await client.post(URL)
    assert response.status_code == 502 and "not public" not in response.text
    assert (await client.get("/api/emails")).json()["total"] == 20
    server.ids.extend([110, 150])
    reopened = create_app()
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}) as other:
            assert sync_counts(await other.post(URL), "full") == {"total": 47, "added": 27, "saved": 47, "failed": 0}
    assert server.searches == [("1:45",), ("1:47",)]
    assert server.batches[2:] == [[110, 150], server.ids[5:25], server.ids[:5]]
    assert (await client.get("/api/emails")).json()["total"] == 47


async def test_empty_and_version_change(inbox):
    client, _, server = inbox
    server.ids = []
    assert sync_counts(await client.post(URL), "full") == {"total": 0, "added": 0, "saved": 0, "failed": 0}
    server.ids = [10, 99]
    assert sync_counts(await client.post(URL), "incremental") == {"total": 2, "added": 2, "saved": 2, "failed": 0}
    server.version += 1
    server.ids = [10]
    assert sync_counts(await client.post(URL), "full") == {"total": 1, "added": 1, "saved": 1, "failed": 0}
    assert (await client.get("/api/emails")).json()["total"] == 1
    assert (await client.get("/api/emails/1")).status_code == 404


async def test_sync_conflict_and_rollback(inbox):
    client, app, server = inbox
    assert (await client.post(URL, headers={"X-MailAgent": ""})).status_code == 403
    assert not server.batches
    async with app.state.sessions.begin() as db:
        await db.execute(text("""CREATE TRIGGER fail BEFORE INSERT ON email_sync_states
            BEGIN SELECT RAISE(ABORT, 'test'); END"""))
    assert (await client.post(URL)).status_code == 500
    async with app.state.sessions() as db:
        assert await db.scalar(text("SELECT COUNT(*) FROM emails")) == 0
        assert await db.scalar(text("SELECT COUNT(*) FROM email_sync_states")) == 0


async def test_restart_after_eighth_body_disconnect(inbox):
    client, app, server = inbox
    server.fail_body = 8
    response = await client.post(URL)
    assert response.status_code == 502 and "not public" not in response.text
    async with app.state.sessions() as db:
        assert await db.scalar(text("SELECT COUNT(*) FROM email_bodies")) == 7
    assert "7/45" in response.json()["detail"] and "读取邮件结构失败（请求超时）" in response.json()["detail"]
    assert server.bodies == server.ids[::-1][:8]
    reopened = create_app()
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}) as other:
            assert sync_counts(await other.post(URL), "incremental") == {
                "total": 45, "added": 0, "saved": 38, "failed": 0,
            }
    assert server.searches[-1] == ("UID", "91:*")
    assert server.bodies[8:] == server.ids[::-1][7:]
    assert len(server.batches) == 3


async def test_body_outcomes(inbox, monkeypatch):
    from mailagent_desktop.adapters import imap

    client, _, server = inbox
    server.ids = [1, 2, 3, 4, 5]
    server.raw = {1: "<p>中文</p>".encode(),
                  2: b"", 3: None, 4: b"x" * 101, 5: b"bad"}
    monkeypatch.setattr(imap, "MAX_MESSAGE_BYTES", 100)
    parse = imap.render_text

    def parse_test(raw, *args):
        if raw == b"bad":
            raise ValueError
        return parse(raw, *args)

    monkeypatch.setattr(imap, "render_text", parse_test)
    assert sync_counts(await client.post(URL), "full") == {"total": 5, "added": 5, "saved": 2, "failed": 3}
    details = [(await client.get(f"/api/emails/{i}")).json() for i in server.ids]
    assert details[0]["body_text"] == "中文"
    assert details[1]["body_status"] == "empty"
    assert [d["body_error"] for d in details[2:]] == ["missing", "too_large", "parse_error"]
    assert (await client.post(URL)).json()["saved"] == 0
    assert len(server.bodies) == 5


async def test_changed_version_before_body(inbox, imap_client):
    client, _, server = inbox
    imap_client.return_value.__enter__.return_value.response.side_effect = [
        ("UIDVALIDITY", [b"7"]), ("UIDVALIDITY", [b"8"]),
    ]
    assert (await client.post(URL)).status_code == 409
    assert server.bodies == []
    assert (await client.get("/api/emails/1")).json()["body_status"] == "pending"


async def test_progress_and_stale_binding_during_download(inbox, imap_client):
    client, app, server = inbox
    server.ids = [1, 2]
    box = imap_client.return_value.__enter__.return_value
    original = box.uid.side_effect
    started, resume = threading.Event(), threading.Event()

    def pause(op, ids, query):
        if ids == "1" and "BODY.PEEK[1]" in query:
            started.set()
            assert resume.wait(10)
        return original(op, ids, query)

    box.uid.side_effect = pause
    task = asyncio.create_task(client.post(URL))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        assert (await client.get(URL + "-progress")).json() == {
            "body_total": 2, "saved": 1, "failed": 0,
        }
        assert (await client.post(URL)).status_code == 409
        assert (await client.get("/api/emails/2")).json()["body_text"] == "Body 2"
        async with app.state.sessions.begin() as db:
            await db.execute(text("UPDATE email_accounts SET binding_version = 2 WHERE id = 1"))
    finally:
        resume.set()
    assert (await task).status_code == 409
    assert (await client.get(URL + "-progress")).json() is None
    assert (await client.get("/api/emails/1")).json()["body_status"] == "pending"


async def test_attachment_download_cache_delete_and_version(inbox, monkeypatch):
    client, app, server = inbox
    server.ids = [5]
    server.files = ('("TEXT" "PLAIN" NIL NIL NIL "BASE64" 8 1 NIL '
                    '("ATTACHMENT" ("FILENAME" "note.txt")))')
    assert (await client.post(URL)).status_code == 200
    assert server.downloads == 0
    assert (await client.get("/api/emails")).json()["items"][0]["attachment_count"] == 1
    assert (await client.get("/api/emails/1")).json()["attachment_count"] == 1
    url = "/api/attachments"
    file = (await client.get(url + "?email_id=1&q=NOTE")).json()["items"][0]
    assert file["filename"] == "note.txt" and not file["local"]
    assert (await client.post(url + "/1/open", headers={"Origin": "https://other.test"})).status_code == 403
    opened = []
    monkeypatch.setattr("os.startfile", opened.append)
    response = await client.post(url + "/1/open")
    assert response.status_code == 200 and response.json()["opened"]
    path = app.state.data_dir / response.json()["relative_path"]
    assert path.read_bytes() == b"Hello" and server.downloads == 1
    # 即使下载时间未写入，列表和打开操作也应命中磁盘缓存。
    async with app.state.sessions.begin() as db:
        assert await db.scalar(text("SELECT downloaded_at FROM email_attachments")) is not None
        await db.execute(text("UPDATE email_attachments SET downloaded_at = NULL"))
    assert (await client.get(url)).json()["items"][0]["local"]
    assert (await client.post(url + "/1/open")).json()["opened"]
    assert server.downloads == 1 and opened == [str(path), str(path)]
    async with app.state.sessions.begin() as db:
        await db.execute(text("UPDATE email_attachments SET downloaded_at = CURRENT_TIMESTAMP"))
    path.unlink()
    assert not (await client.get(url)).json()["items"][0]["local"]
    assert (await client.post(url + "/1/download")).status_code == 200
    assert server.downloads == 2 and len(opened) == 2
    server.version += 1
    server.files = ""
    await client.post(URL)
    assert (await client.get(url)).json()["total"] == 0
    assert (await client.post(url + "/1/open")).status_code == 404


async def test_backfill_and_unsafe_file(inbox, monkeypatch):
    client, app, server = inbox
    server.ids = [2]
    await client.post(URL)
    async with app.state.sessions.begin() as db:
        await db.execute(text("UPDATE emails SET parts_checked=0"))
    server.files = ('("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 8 NIL '
                    '("ATTACHMENT" ("FILENAME" "../../bad.exe")))')
    server.raw[2] = b"updated"
    assert (await client.post(URL)).json()["added"] == 0
    assert (await client.get("/api/emails/1")).json()["body_text"] == "Body 2"
    assert (await client.post(URL)).json()["saved"] == 0
    monkeypatch.setattr("os.startfile", lambda *_: pytest.fail("unsafe auto-open"))
    result = (await client.post("/api/attachments/1/open")).json()
    assert not result["opened"] and result["relative_path"].endswith(".download")
    assert (app.state.data_dir / result["relative_path"]).resolve().parent == (
        app.state.data_dir / "attachments" / "1" / "1")
    from mailagent_desktop.emails.sync import SyncProgress, sync_inbox
    await sync_inbox(app.state.sessions, 1, SyncProgress(), reparse=True)
    assert (await client.get("/api/emails/1")).json()["body_text"] == "updated"
    assert (await client.get("/api/attachments")).json()["total"] == 1


async def test_large_attachment_does_not_block_body(inbox):
    client, _, server = inbox
    server.ids = [1]
    server.files = ('("APPLICATION" "PDF" NIL NIL NIL "BASE64" 90000000 NIL '
                    '("ATTACHMENT" ("FILENAME" "large.pdf")))')
    assert (await client.post(URL)).json()["saved"] == 1
    assert (await client.get("/api/emails/1")).json()["body_text"] == "Body 1"
    assert (await client.post("/api/attachments/1/open")).status_code == 413
    assert server.downloads == 0


async def test_attachment_bad_section_does_not_publish(inbox, imap_client):
    client, app, server = inbox
    server.ids = [1]
    server.files = ('("APPLICATION" "PDF" NIL NIL NIL "BASE64" 8 NIL '
                    '("ATTACHMENT" ("FILENAME" "note.pdf")))')
    assert (await client.post(URL)).status_code == 200
    box = imap_client.return_value.__enter__.return_value
    box.uid.side_effect = None
    box.uid.return_value = ("OK", [(b"1 (UID 1 BODY[3]<0>", b"SGVsbG8="), b")"])
    assert (await client.post("/api/attachments/1/download")).status_code == 502
    assert not (app.state.data_dir / "attachments").exists()
    assert not (await client.get("/api/attachments")).json()["items"][0]["local"]


async def test_body_size_mismatch_saved_without_retry(inbox, imap_client):
    client, _, server = inbox
    server.ids = [710, 711]
    box = imap_client.return_value.__enter__.return_value
    original = box.uid.side_effect

    def short(op, ids, query, *args):
        if ids == "711" and "BODY.PEEK[1]" in query:
            # 声明长度与实际回复不同，仍按实际文本保存。
            return "OK", [(b"1 (UID 711 BODY[1]<0>", b"short"), b")"]
        return original(op, ids, query, *args)

    box.uid.side_effect = short
    assert sync_counts(await client.post(URL), "full") == {"total": 2, "added": 2, "saved": 2, "failed": 0}
    assert (await client.get("/api/emails/2")).json()["body_text"] == "short"
    assert (await client.get("/api/emails/1")).json()["body_text"] == "Body 710"
    assert (await client.post(URL)).json()["saved"] == 0
    assert server.bodies == [711, 710]


async def test_incremental_23_messages_and_no_changes(inbox):
    client, app, server = inbox
    server.ids = [2, 7]
    assert (await client.post(URL)).status_code == 200
    new_ids = list(range(10, 56, 2))
    server.ids.extend(new_ids)
    assert sync_counts(await client.post(URL), "incremental") == {"total": 25, "added": 23, "saved": 23, "failed": 0}
    assert server.batches == [[2, 7], new_ids[:20], new_ids[20:]]
    assert sync_counts(await client.post(URL), "incremental") == {"total": 25, "added": 0, "saved": 0, "failed": 0}
    assert server.searches == [("1:2",), ("UID", "8:*"), ("UID", "55:*")]
    assert len(server.bodies) == 25
    async with app.state.sessions() as db:
        state = await db.scalar(select(EmailSyncState))
        assert state.initial_sync_completed and (state.oldest_uid, state.last_uid) == (2, 54)


async def test_incremental_resume_after_batch_failure(inbox):
    client, app, server = inbox
    server.ids = [10]
    await client.post(URL)
    server.ids.extend(range(11, 34))
    server.fail = 3
    assert (await client.post(URL)).status_code == 502
    async with app.state.sessions() as db:
        state = await db.scalar(select(EmailSyncState))
        assert state.initial_sync_completed and state.last_uid == 30
    assert sync_counts(await client.post(URL), "incremental") == {"total": 24, "added": 3, "saved": 23, "failed": 0}
    assert server.searches[-1] == ("UID", "31:*")
    assert server.batches[-1] == [31, 32, 33]


async def test_force_check_and_legacy_state(inbox):
    client, app, server = inbox
    server.ids = [2, 9, 17]
    await client.post(URL)
    async with app.state.sessions.begin() as db:
        await db.execute(text("UPDATE email_sync_states SET initial_sync_completed=0"))
    assert (await client.post(URL)).json()["added"] == 0
    assert server.searches[-1] == ("1:3",)
    async with app.state.sessions.begin() as db:
        await db.execute(text("DELETE FROM emails WHERE uid=9"))
    assert (await client.post(URL)).json()["added"] == 0
    assert server.searches[-1] == ("UID", "18:*")
    assert sync_counts(await client.post(URL + "?full=true"), "full") == {
        "total": 3, "added": 1, "saved": 1, "failed": 0,
    }
    assert server.searches[-1] == ("1:3",)
    assert server.batches == [[2, 9, 17], [9]]
    assert server.bodies == [17, 9, 2, 9]
    assert (await client.post(URL)).json()["added"] == 0
    assert server.searches[-1] == ("UID", "18:*")


ACCOUNT = "/api/email-accounts/1"
NOTE = ('("TEXT" "PLAIN" NIL NIL NIL "BASE64" 8 1 NIL '
        '("ATTACHMENT" ("FILENAME" "note.txt")))')


@pytest.mark.parametrize("option", ["", "?delete_files=true"])
async def test_remove_mailbox(inbox, option):
    client, app, server = inbox
    server.ids, server.files = [5], NOTE
    async with app.state.sessions.begin() as db:
        other = EmailAccount(provider="qq", email="23456@qq.com", account_key="23456@qq.com",
                             auth_type="app_password")
        await set_credential(db, other, SecretStr("other"))
    paths = []
    for n in (1, 2):
        assert (await client.post(f"/api/email-accounts/{n}/sync")).status_code == 200
        result = (await client.post(f"/api/attachments/{n}/download")).json()
        paths.append(app.state.data_dir / result["relative_path"])
    extra = paths[0].with_name("personal.txt")
    extra.write_bytes(b"keep")
    paths[0].write_bytes(b"changed")
    assert (await client.delete(ACCOUNT, headers={"Origin": "https://example.org"})).status_code == 403
    assert (await client.delete(ACCOUNT + option)).json() == {"cleanup_failed": 0}
    assert (await client.delete(ACCOUNT)).status_code == 404
    assert extra.read_bytes() == b"keep" and paths[1].read_bytes() == b"Hello"
    assert paths[0].exists() == (not option)
    if not option:
        assert paths[0].read_bytes() == b"changed"
    assert (await client.get("/api/emails/1")).status_code == 404
    assert (await client.get("/api/emails/2")).json()["body_text"] == "Body 5"
    assert (await client.post("/api/attachments/1/download")).status_code == 404
    async with app.state.sessions.begin() as db:
        for table in ("email_accounts", "emails", "email_bodies", "email_sync_states", "email_attachments"):
            assert await db.scalar(text(f"SELECT count(*) FROM {table}")) == 1


@pytest.mark.parametrize("phase", ["header", "body", "file"])
async def test_remove_during_transfer(inbox, imap_client, phase):
    client, app, server = inbox
    server.ids, server.files = [5], NOTE
    if phase == "file":
        assert (await client.post(URL)).status_code == 200
    box = imap_client.return_value.__enter__.return_value
    original = box.uid.side_effect
    started, resume = threading.Event(), threading.Event()
    marker = {"header": "HEADER.FIELDS", "body": "BODY.PEEK[1]", "file": "BODY.PEEK[2]"}[phase]

    def pause(op, ids, query, *args):
        if marker in query:
            started.set()
            assert resume.wait(10)
        return original(op, ids, query, *args)

    box.uid.side_effect = pause
    task = asyncio.create_task(client.post("/api/attachments/1/download" if phase == "file" else URL))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        assert (await client.delete(ACCOUNT + "?delete_files=true")).status_code == 200
        async with app.state.sessions.begin() as db:
            new = EmailAccount(provider="qq", email="12345@qq.com", account_key="12345@qq.com",
                               auth_type="app_password")
            await set_credential(db, new, SecretStr("new"))
            assert new.id != 1
    finally:
        resume.set()
    assert (await task).status_code == 409
    assert (await client.get("/api/emails")).json()["total"] == 0
    assert not (app.state.data_dir / "attachments").exists()


async def test_remove_rollback_and_locked_file(inbox, monkeypatch):
    client, app, server = inbox
    server.ids, server.files = [5], NOTE
    await client.post(URL)
    result = (await client.post("/api/attachments/1/download")).json()
    path = app.state.data_dir / result["relative_path"]
    async with app.state.sessions.begin() as db:
        await db.execute(text("""CREATE TRIGGER stop_remove BEFORE DELETE ON email_accounts
                               BEGIN SELECT RAISE(ABORT, 'stop'); END"""))
    url = ACCOUNT + "?delete_files=true"
    assert (await client.delete(url)).status_code == 500
    assert path.is_file() and (await client.get("/api/emails")).json()["total"] == 1
    async with app.state.sessions.begin() as db:
        await db.execute(text("DROP TRIGGER stop_remove"))
    with monkeypatch.context() as patch:
        def locked(*args, **kwargs):
            raise PermissionError
        patch.setattr(type(path), "unlink", locked)
        assert (await client.delete(url)).json() == {"cleanup_failed": 1}
    assert path.is_file() and (await client.get("/api/emails")).json()["total"] == 0


async def test_page_sync_and_rebind(inbox, imap_client):
    import imaplib

    client, app, server = inbox
    server.ids = [1]
    assert not hasattr(app.state, "scheduler")
    assert (await client.get("/api/email-accounts/schedules")).status_code in (404, 405)
    assert (await client.put(ACCOUNT + "/schedule", json={"minutes": 5})).status_code == 404
    assert not imap_client.called
    login = imap_client.return_value.__enter__.return_value.login
    login.side_effect = imaplib.IMAP4.error("rejected")
    assert (await client.post(URL)).status_code == 400
    login.side_effect = None
    assert (await client.post(URL)).status_code == 400
    assert login.call_count == 1
    rebound = await client.post("/api/email-accounts/qq",
                                json={"email": "12345@qq.com", "auth_code": "example-test-only-credential"})
    assert rebound.status_code == 201
    assert (await client.post(URL)).json()["added"] == 1
    server.ids.append(3)
    assert (await client.post(URL)).json()["added"] == 1
    assert server.bodies == [1, 3]


async def test_three_parallel_mailboxes_and_queued_duplicate(inbox, imap_client):
    client, app, server = inbox
    server.ids = [1, 3, 5]
    async with app.state.sessions.begin() as db:
        for n in range(2, 5):
            email = f"{n}2345@qq.com"
            other = EmailAccount(provider="qq", email=email, account_key=email, auth_type="app_password")
            await set_credential(db, other, SecretStr("other"))

    # 三个 IMAP 工作线程在登录处会合，放行之前第四个邮箱应仍在排队。
    started, release = threading.Event(), threading.Event()
    barrier = threading.Barrier(3, action=started.set)

    def login(*args):
        if not release.is_set():
            barrier.wait(10)
            assert release.wait(10)

    box = imap_client.return_value.__enter__.return_value
    box.login.side_effect = login
    urls = [f"/api/email-accounts/{n}/sync" for n in range(1, 5)]
    tasks = [asyncio.create_task(client.post(url)) for url in urls]
    try:
        assert await asyncio.to_thread(started.wait, 10)
        assert len(app.state.syncing) == 4 and box.login.call_count == 3
        for url in urls:
            duplicate = await client.post(url)
            assert duplicate.status_code == 409 and duplicate.headers["X-Sync-Busy"] == "1"
        assert box.login.call_count == 3
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert not app.state.syncing
    assert [r.json().get("saved") for r in results] == [3] * 4
    assert (await client.get("/api/emails")).json()["total"] == 12
    server.ids.append(7)
    again = await asyncio.gather(*(client.post(url) for url in urls))
    assert [r.json().get("added") for r in again] == [1] * 4
    assert (await client.get("/api/emails")).json()["total"] == 16


@pytest.mark.parametrize("reply, expected, review", [
    ("", "alice@example.org", False),
    ("Reply-To: Team <team@example.org>\r\n", "team@example.org", True),
    ("Reply-To: a@example.org, b@example.org\r\n", None, True),
    ("Reply-To: invalid\r\n", None, True),
    ("Reply-To: \r\n", None, True),
    ("Reply-To: one@example.org\r\nReply-To: two@example.org\r\n", None, True),
])
async def test_reply_from_synced_headers(inbox, reply, expected, review):
    client, app, server = inbox
    server.ids = [9]
    server.headers = ("From: Alice <alice@example.org>\r\n" + reply
                      + "Message-ID: <parent@example.org>\r\nIn-Reply-To: <b@example.org>\r\n"
                      "References: <a@example.org>\r\n <b@example.org>\r\n")
    assert (await client.post(URL)).is_success
    target = await prepare_reply(app.state.sessions, email_id=1, account_id=1)
    assert target.sender_account == "12345@qq.com"
    assert target.recipient == expected and target.needs_review is review
    assert target.in_reply_to == "<parent@example.org>"
    assert target.references == ("<a@example.org>", "<b@example.org>", "<parent@example.org>")
    assert server.batches == [[9]]


@pytest.mark.parametrize("case", ["ok", "timeout", "version", "account", "binding", "uid"])
async def test_reply_backfill(inbox, monkeypatch, case):
    client, app, server = inbox
    server.ids = [9]
    assert (await client.post(URL)).is_success
    sessions = app.state.sessions
    async with sessions.begin() as db:
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = False
        mail.sender = "old@example.org"
    server.headers = ("From: user@example.org\r\nIn-Reply-To: <older@test.org>\r\n"
                      "Message-ID: <current@test.org>\r\n")
    if case == "timeout":
        server.fail = 2
    if case == "version":
        server.version += 1
    if case in ("binding", "uid"):
        from mailagent_desktop.adapters.imap import IMAPAdapter
        fetch = IMAPAdapter.fetch_reply_headers

        async def concurrent_change(*args, **kwargs):
            data = await fetch(*args, **kwargs)
            async with sessions.begin() as db:
                if case == "binding":
                    (await db.get(EmailAccount, 1)).binding_version += 1
                else:
                    (await db.get(Email, 1)).uid += 1
            return data

        monkeypatch.setattr(IMAPAdapter, "fetch_reply_headers", concurrent_change)

    if case == "ok":
        for _ in range(2):
            target = await prepare_reply(sessions, email_id=1, account_id=1)
            assert target.recipient == "user@example.org"
            assert target.references == ("<older@test.org>", "<current@test.org>")
        assert server.batches == [[9], [9]]
    else:
        exc = {"version": MailboxChanged, "timeout": ProviderUnavailable}.get(case, SyncConflict)
        with pytest.raises(exc):
            await prepare_reply(sessions, email_id=1, account_id=2 if case == "account" else 1)
        if case in ("account", "version"):
            assert server.batches == [[9]]
    async with sessions() as db:
        mail = await db.get(Email, 1)
        assert mail.reply_headers_checked is (case == "ok")
        assert mail.sender == "old@example.org"
    assert server.bodies == [9]
