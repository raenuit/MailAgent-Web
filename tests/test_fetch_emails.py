import imaplib
from datetime import datetime

import pytest
from pydantic import SecretStr

from mailagent_desktop.adapters.base import ProviderUnavailable
from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.adapters.metadata import SyncCursor

pytestmark = pytest.mark.anyio


@pytest.fixture
def mailbox(imap_client):
    box = imap_client.return_value.__enter__.return_value
    box.select.return_value = ("OK", [b"52"])
    box.response.side_effect = lambda name: (name, [b"42" if name == "UIDVALIDITY" else None])
    return box


def fetch_rows(uids):
    rows = []
    for uid in reversed(uids):
        rows.append((b'1 (INTERNALDATE "12-Dec-2026 01:30:00 +0800" BODY[HEADER.FIELDS (SUBJECT FROM TO CC REPLY-TO MESSAGE-ID IN-REPLY-TO REFERENCES)] {100}',
                     b"Subject: =?utf-8?B?5rWL6K+V?=\r\nFrom: Alice <a@example.com>\r\n"
                     b"To: b@example.com\r\nCc: c@example.com\r\n\r\n"))
        rows.append(f" UID {uid})".encode())
    return "OK", rows


async def read_body(version=42):
    return await get_adapter("qq").fetch_body("12345@qq.com", SecretStr("fake"), uid_validity=version, uid=501)


def test_large_inbox_uid_windows(mailbox):
    mailbox.select.return_value = ("OK", [b"4001"])
    ids = list(range(1, 8002, 2))
    mailbox.uid.side_effect = [
        ("OK", [" ".join(map(str, ids[start:start+2000])).encode()])
        for start in range(0, len(ids), 2000)
    ]
    with get_adapter("qq").header_reader("12345@qq.com", SecretStr("fake")) as (version, total, found, _):
        assert version == 42 and total == 4001 and found == ids
    assert [c.args[2] for c in mailbox.uid.call_args_list] == ["1:2000", "2001:4000", "4001:4001"]


def structure(uid, size, kind="PLAIN"):
    return "OK", [f'1 (BODYSTRUCTURE ("TEXT" "{kind}" NIL NIL NIL "8BIT" {size} 1) UID {uid})'.encode()]


def section(uid, raw):
    return "OK", [(b"1 (BODY[1]<0>", raw), f" UID {uid})".encode()]


def test_reuse_readonly_connection_for_two_bodies(imap_client, mailbox):
    mailbox.uid.side_effect = [structure(501, 5), section(501, b"first"),
                               structure(508, 6), section(508, b"second")]
    adapter = get_adapter("qq")
    with adapter.body_reader("12345@qq.com", SecretStr("fake"), uid_validity=42) as read:
        assert read(501) == "first"
        assert read(508) == "second"
    imap_client.assert_called_once()
    mailbox.login.assert_called_once()
    mailbox.select.assert_called_once_with("INBOX", readonly=True)
    assert [call.args[1] for call in mailbox.uid.call_args_list] == ["501", "501", "508", "508"]
    assert "BODY.PEEK[1]" in mailbox.uid.call_args.args[2]
    imap_client.return_value.__exit__.assert_called_once()


async def test_body_mime_and_readonly(mailbox):
    from email.message import EmailMessage

    msg = EmailMessage()
    msg.set_content("面试通知", charset="gb18030")
    msg.add_alternative("<b>alternative</b>", subtype="html")
    msg.add_attachment("attachment", filename="note.txt")
    from mailagent_desktop.adapters.body import parse_body
    assert parse_body(msg.as_bytes()) == "面试通知"
    mailbox.uid.side_effect = [structure(501, 8), section(501, "面试通知".encode("gbk"))]
    assert await read_body() == "面试通知"
    mailbox.select.assert_called_once_with("INBOX", readonly=True)
    assert mailbox.uid.call_args.args[:2] == ("FETCH", "501")
    assert "BODY.PEEK[1]<0." in mailbox.uid.call_args.args[2]


async def test_body_html(mailbox):
    raw = b"<style>css</style><p>A &amp; B</p><script>hidden</script>"
    mailbox.uid.side_effect = [structure(501, len(raw), "HTML"), section(501, raw)]
    assert await read_body() == "A & B"


async def test_body_guardrails(mailbox, monkeypatch):
    from mailagent_desktop.adapters.base import MailboxChanged, MessageMissing, MessageTooLarge

    with pytest.raises(MailboxChanged):
        await read_body(41)
    mailbox.uid.assert_not_called()
    mailbox.uid.return_value = ("OK", [None])
    with pytest.raises(MessageMissing):
        await read_body()
    mailbox.uid.side_effect = [structure(501, 5), section(502, b"wrong")]
    with pytest.raises(ProviderUnavailable):
        await read_body()
    monkeypatch.setattr("mailagent_desktop.adapters.imap.MAX_MESSAGE_BYTES", 4)
    mailbox.uid.side_effect = [structure(501, 3), section(501, b"12345")]
    with pytest.raises(MessageTooLarge):
        await read_body()


async def fetch(**kwargs):
    return await get_adapter("qq").fetch_emails("12345@qq.com", SecretStr("fake"), **kwargs)


@pytest.mark.parametrize("cursor", [None, SyncCursor(35, 999)])
async def test_recent_and_version_reset(mailbox, cursor):
    uids = list(range(101, 141, 2))
    mailbox.uid.side_effect = [("OK", [" ".join(map(str, uids)).encode()]), fetch_rows(uids)]
    batch = await fetch(cursor=cursor)
    mailbox.select.assert_called_once_with("INBOX", readonly=True)
    assert mailbox.uid.call_args_list[0].args == ("SEARCH", None, "33:52")
    assert "BODY.PEEK[HEADER.FIELDS" in mailbox.uid.call_args.args[2]
    assert [m.uid for m in batch.messages] == uids
    assert batch.next_cursor == SyncCursor(42, 139)
    first = batch.messages[0]
    assert first.subject == "测试" and first.sender == "Alice <a@example.com>"
    assert first.recipients == ["b@example.com", "c@example.com"]
    assert first.received_at == datetime(2026, 12, 11, 17, 30)


async def test_incremental(mailbox):
    mailbox.uid.side_effect = [("OK", [b"19 20 21 25 27"]), fetch_rows([21, 25])]
    batch = await fetch(cursor=SyncCursor(42, 20), limit=2)
    assert mailbox.uid.call_args_list[0].args == ("SEARCH", None, "UID", "21:*")
    assert batch.has_more and batch.next_cursor == SyncCursor(42, 25)
    assert [m.uid for m in batch.messages] == [21, 25]


async def test_empty_and_no_changes(mailbox):
    mailbox.select.return_value = ("OK", [b"0"])
    assert (await fetch()).next_cursor == SyncCursor(42, 0)
    mailbox.uid.assert_not_called()
    mailbox.select.return_value = ("OK", [b"12"])
    mailbox.uid.return_value = ("OK", [b""])
    cursor = SyncCursor(42, 123)
    assert (await fetch(cursor=cursor)).next_cursor == cursor
    assert mailbox.uid.call_count == 1


async def test_incomplete_batch(mailbox):
    mailbox.uid.side_effect = [("OK", [b"2 4"]), fetch_rows([4])]
    with pytest.raises(ProviderUnavailable):
        await fetch(limit=2)


async def test_missing_version(mailbox):
    mailbox.response.side_effect = lambda name: (name, [None])
    with pytest.raises(ProviderUnavailable):
        await fetch()
    mailbox.uid.assert_not_called()


async def test_no_new_uid_skips_search(mailbox):
    mailbox.response.side_effect = lambda name: (name, [b"42" if name == "UIDVALIDITY" else b"124"])
    cursor = SyncCursor(42, 123)
    result = await fetch(cursor=cursor)
    assert result.messages == [] and result.next_cursor == cursor
    mailbox.uid.assert_not_called()


async def test_star_range_returns_last_old_uid(mailbox):
    mailbox.uid.return_value = ("OK", [b"123"])
    cursor = SyncCursor(42, 123)
    batch = await fetch(cursor=cursor)
    assert not batch.messages and batch.next_cursor == cursor
    mailbox.uid.assert_called_once_with("SEARCH", None, "UID", "124:*")


@pytest.mark.parametrize("failure", [
    ("NO", [b"denied"]),
    imaplib.IMAP4.error("UID command error: BAD invalid search"),
])
async def test_range_rejected_falls_back_to_ids_only(mailbox, failure):
    mailbox.uid.side_effect = [failure, ("OK", [b"100 105 109 117 119"]), fetch_rows([109, 117])]
    result = await fetch(cursor=SyncCursor(42, 105), limit=2)
    assert mailbox.uid.call_args_list[1].args == ("SEARCH", None, "ALL")
    assert mailbox.uid.call_args_list[2].args[1] == "109,117"
    assert result.has_more and result.next_cursor == SyncCursor(42, 117)


@pytest.mark.parametrize("problem,reason", [
    (imaplib.IMAP4.abort("private"), "连接中断"),
    (TimeoutError("private"), "请求超时"),
    (imaplib.IMAP4.error("private"), "IMAP 命令"),
])
async def test_incremental_error_identifies_stage(mailbox, problem, reason):
    mailbox.uid.side_effect = problem
    with pytest.raises(ProviderUnavailable, match="增量查询 UID SEARCH") as exc:
        await fetch(cursor=SyncCursor(42, 105))
    assert reason in str(exc.value) and "private" not in str(exc.value)
    assert mailbox.uid.call_count == 1


async def test_incremental_fallback_error_not_empty_success(mailbox):
    mailbox.uid.side_effect = [("NO", [None]), ("NO", [None])]
    with pytest.raises(ProviderUnavailable, match="兼容查询"):
        await fetch(cursor=SyncCursor(42, 105))
