import asyncio
from uuid import uuid4

import pytest

from mailagent_desktop.emails import sending
from mailagent_desktop.emails.drafts import DraftConflict, create_draft, get_draft, update_draft, delete_draft
from mailagent_desktop.emails.models import Email
from test_drafts import TEXT
from test_summary import inbox

pytestmark = pytest.mark.anyio


def path(d):
    return f"/api/drafts/{d.id}"


async def preview(client, d):
    return await client.post(path(d) + "/send-preview", json=dict(
        account_id=d.email_account_id, expected_version=d.version))


async def confirmation(client, d):
    result = await preview(client, d)
    assert result.status_code == 200, result.text
    data = result.json()
    review = data.pop("review")
    data.pop("previous")
    assert review["content"] == TEXT.model_dump(mode="json")
    assert review["sender"] == f"{d.email_account_id}@example.test"
    return data


async def test_review_version_and_account(inbox):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    await confirmation(client, d)
    assert (await client.post(path(d) + "/send-preview", json=dict(account_id=2, expected_version=1))).status_code == 409
    await update_draft(sessions, d.id, TEXT, expected_version=1)
    assert (await preview(client, d)).status_code == 409


@pytest.mark.parametrize("changes", [dict(to_addresses=()), dict(cc=("a@b.com\nBcc: e@x.com",)),
                                     dict(subject="hello\r\nCc: a@b.com"), dict(body=" "), dict(to_addresses=("bad",))])
async def test_invalid(inbox, changes):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT.model_copy(update=changes), account_id=1)
    assert (await preview(client, d)).status_code == 409


@pytest.fixture(autouse=True)
def smtp(monkeypatch):
    from unittest.mock import MagicMock, AsyncMock
    from pydantic import SecretStr
    server = MagicMock()
    server.mail.return_value = server.rcpt.return_value = server.data.return_value = (250, b"ok")
    server.factory = MagicMock(return_value=server)
    monkeypatch.setattr(sending.qq_smtp.smtplib, "SMTP_SSL", server.factory)
    monkeypatch.setattr(sending, "read_credential", AsyncMock(return_value=SecretStr("fake-code")))
    return server


async def test_reply_and_replay(inbox, smtp):
    from email import policy
    from email.parser import BytesParser
    client, sessions, _ = inbox
    async with sessions.begin() as db:
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = True
        mail.message_id = "<parent@example.test>"
        mail.references_header = "<root@example.test>"
    d = await create_draft(sessions, TEXT, original_email_id=1)
    data = await confirmation(client, d)
    response = await client.post(path(d) + "/send", json=data)
    assert response.json()["status"] == "accepted", response.text
    assert not await get_draft(sessions, d.id)
    assert (await client.post(path(d) + "/send", json=data)).json() == response.json()
    assert (await client.get("/api/send-attempts/" + data["idempotency_key"])).json() == response.json()
    assert smtp.factory.call_args.kwargs["timeout"] == 20
    smtp.login.assert_called_once_with("1@example.test", "fake-code")
    smtp.data.assert_called_once()
    msg = BytesParser(policy=policy.default).parsebytes(smtp.data.call_args.args[0])
    assert msg["In-Reply-To"] == mail.message_id
    assert msg["References"] == "<root@example.test> <parent@example.test>"
    assert msg["To"] == TEXT.to_addresses[0] and msg["Cc"] == TEXT.cc[0]
    assert msg["Subject"] == TEXT.subject and msg.get_content().strip() == TEXT.body


async def test_race(inbox, smtp):
    import threading
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    key1, key2 = await confirmation(client, d), await confirmation(client, d)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def wait(payload):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(6)
        return 250, b"ok"

    smtp.data.side_effect = wait
    url = path(d) + "/send"
    first = asyncio.create_task(client.post(url, json=key1))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        assert (await client.post(url, json=key1)).json()["status"] == "sending"
        assert (await client.post(url, json=key2)).status_code == 409
        for ai in [True, False]:
            with pytest.raises(DraftConflict):
                await update_draft(sessions, d.id, TEXT, expected_version=1, ai_edit=ai)
        with pytest.raises(DraftConflict):
            await delete_draft(sessions, d.id, expected_version=1)
        assert (await client.delete("/api/email-accounts/1")).status_code == 409
    finally:
        release.set()
    assert (await first).json()["status"] == "accepted"
    smtp.data.assert_called_once()


async def test_wrong_account_stale_and_forged(inbox, smtp):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    other = await create_draft(sessions, TEXT, account_id=2)
    key = await confirmation(client, d)
    url = path(d) + "/send"
    assert (await client.post(path(other) + "/send", json=key)).status_code == 409
    assert (await client.post(url, json={**key, "token": "x"*42})).status_code == 409
    assert (await client.post(url, json={**key, "account_id": 2})).status_code == 422
    await update_draft(sessions, d.id, TEXT, expected_version=1, ai_edit=True)
    assert (await client.post(url, json=key)).status_code == 409
    smtp.factory.assert_not_called()


async def test_partial_rejection(inbox, smtp):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    data = await confirmation(client, d)
    smtp.rcpt.side_effect = [(250, b"ok"), (550, b"private")]
    result = await client.post(path(d) + "/send", json=data)
    assert result.json()["status"] == "failed" and "private" not in result.text
    smtp.data.assert_not_called()
    assert await get_draft(sessions, d.id) == d


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionResetError(), sending.qq_smtp.smtplib.SMTPServerDisconnected()])
async def test_lost_response(inbox, smtp, failure):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    data = await confirmation(client, d)
    smtp.data.side_effect = failure
    url = path(d) + "/send"
    for _ in range(2):
        assert (await client.post(url, json=data)).json()["status"] == "unknown"
    assert (await client.get("/api/drafts")).json()["items"][0]["send_status"] == "unknown"
    assert (await preview(client, d)).json()["previous"]["status"] == "unknown"
    again = await confirmation(client, d)
    assert (await client.post(url, json=again)).status_code == 409
    smtp.data.assert_called_once()
    assert await get_draft(sessions, d.id) == d
    smtp.data.side_effect = None
    assert (await client.post(url, json={**again, "checked_unknown": True})).json()["status"] == "accepted"


async def test_recover_after_crash(inbox, smtp):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    key = uuid4().hex
    async with sessions.begin() as db:
        db.add(sending.SendAttempt(draft_id=d.id, draft_version=1, account_id=1, binding_version=1,
                                   idempotency_key=key, message_id="<x@example.test>", status="sending"))
    await sending.Reviews().recover(sessions)
    assert (await client.get("/api/send-attempts/" + key)).json()["status"] == "unknown"
    assert await get_draft(sessions, d.id) == d
    smtp.factory.assert_not_called()


async def test_expired_ticket(inbox, smtp, monkeypatch):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    data = await confirmation(client, d)
    monkeypatch.setattr(sending, "monotonic", lambda: float("inf"))
    assert (await client.post(path(d) + "/send", json=data)).status_code == 409
    smtp.factory.assert_not_called()


async def test_auth_failure_and_retry(inbox, smtp):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    data = await confirmation(client, d)
    smtp.login.side_effect = sending.qq_smtp.smtplib.SMTPAuthenticationError(535, b"private")
    url = path(d) + "/send"
    failure = await client.post(url, json=data)
    assert failure.json()["status"] == "failed" and "private" not in failure.text
    assert await get_draft(sessions, d.id) == d
    smtp.login.side_effect = None
    assert (await client.post(url, json=data)).json()["status"] == "failed"
    assert (await client.post(url, json=await confirmation(client, d))).json()["status"] == "accepted"
    smtp.data.assert_called_once()


async def test_chat_cannot_send_even_with_forged_call(inbox, smtp):
    import json
    from test_chat import URL, sdk, stream, tool
    client, sessions, factory = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    calls = []

    def handler(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1:
            return tool("send_email", json.dumps(dict(draft_id=d.id)))
        return stream((dict(role="assistant", content="只能保存草稿。"), "stop"))

    factory.side_effect = [sdk(handler)]
    response = await client.post(URL, json=dict(question="请直接把草稿发送出去", account_ids=[1]))
    assert response.status_code == 200 and calls
    assert all("send" not in t["function"]["name"] for r in calls for t in r.get("tools", []))
    assert await get_draft(sessions, d.id) == d
    smtp.factory.assert_not_called()


async def test_account_rebinding(inbox, smtp):
    client, sessions, _ = inbox
    d = await create_draft(sessions, TEXT, account_id=1)
    key = await confirmation(client, d)
    async with sessions.begin() as db:
        (await db.get(sending.EmailAccount, 1)).binding_version += 1
    assert (await client.post(path(d) + "/send", json=key)).status_code == 409
    smtp.factory.assert_not_called()


async def test_changed_reply_headers(inbox, smtp):
    client, sessions, _ = inbox
    async with sessions.begin() as db:
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = True
        mail.message_id = "<a@example.test>"
    d = await create_draft(sessions, TEXT, original_email_id=1)
    key = await confirmation(client, d)
    async with sessions.begin() as db:
        (await db.get(Email, 1)).message_id = "<b@example.test>"
    assert (await client.post(path(d) + "/send", json=key)).status_code == 409
    smtp.factory.assert_not_called()


async def test_dpapi_and_untrusted_reply_headers(inbox, smtp, monkeypatch):
    from mailagent_desktop.email_accounts import credentials
    from pydantic import SecretStr
    client, sessions, _ = inbox
    monkeypatch.setattr(sending, "read_credential", credentials.read_credential)
    async with sessions.begin() as db:
        account = await db.get(sending.EmailAccount, 1)
        await credentials.set_credential(db, account, SecretStr("simulated-code-only"))
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = True
        mail.message_id = "<a@example.test>\r\nBcc: nobody@example.test"
        mail.references_header = "<root@example.test>\r\nBcc: nobody@example.test"
    d = await create_draft(sessions, TEXT, original_email_id=1)
    key = await confirmation(client, d)
    smtp.factory.assert_not_called()
    response = await client.post(path(d) + "/send", json=key)
    assert response.json()["status"] == "accepted"
    smtp.login.assert_called_once_with("1@example.test", "simulated-code-only")
    assert b"nobody" not in smtp.data.call_args.args[0]
    assert "simulated-code-only" not in response.text


async def test_server_refuses_data(inbox, smtp):
    client, sessions, _ = inbox
    smtp.data.return_value = (554, b"private diagnostic")
    d = await create_draft(sessions, TEXT, account_id=1)
    key = await confirmation(client, d)
    response = await client.post(path(d) + "/send", json=key)
    assert response.json()["status"] == "failed"
    assert "private" not in response.text
    assert await get_draft(sessions, d.id) == d
