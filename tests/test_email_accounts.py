import asyncio
import imaplib
import os
from unittest.mock import AsyncMock

import httpx
from pydantic import SecretStr
import pytest
from sqlalchemy import func, select

from mailagent_desktop.email_accounts.credentials import CredentialError, read_credential
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.models import Email
from mailagent_desktop.web.app import create_app

pytestmark = pytest.mark.anyio
windows = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
URL = "/api/email-accounts/qq"
ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN, "X-MailAgent": "desktop"}
CODE = "example-test-only-credential"
PAYLOAD = {"email": " 12345@QQ.com ", "auth_code": CODE}
SUMMARY = {"id": 1, "email": "12345@qq.com"}


@pytest.fixture
async def binding(tmp_path, monkeypatch, imap_client):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    box = imap_client.return_value.__enter__.return_value
    box.select.return_value = ("OK", [b"0"])
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=ORIGIN, headers=HEADERS) as client:
            yield client, app.state.sessions, box


@windows
async def test_bind_and_reopen(binding, tmp_path, caplog):
    client, sessions, box = binding
    assert (await client.get("/api/email-accounts")).headers["x-mailagent-mode"] == "local"
    response = await client.post(URL, json=PAYLOAD)
    assert response.status_code == 201 and response.json() == SUMMARY
    assert response.headers["cache-control"] == "no-store"
    box.login.assert_called_once_with(SUMMARY["email"], CODE)
    box.select.assert_called_once_with("INBOX", readonly=True)
    box.uid.assert_not_called()
    assert (await client.post(URL, json=PAYLOAD)).status_code == 409
    assert box.login.call_count == 1
    async with sessions() as db:
        assert await db.scalar(select(func.count(Email.id))) == 0
    new = create_app()
    async with new.router.lifespan_context(new):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=new), base_url=ORIGIN) as other:
            assert (await other.get("/api/email-accounts")).json() == [SUMMARY]
        async with new.state.sessions() as db:
            assert await read_credential(db, 1) == SecretStr(CODE)
    assert CODE.encode() not in (tmp_path / "mailagent.sqlite3").read_bytes()
    assert CODE not in caplog.text


async def test_validation_and_origin(binding, imap_client, caplog):
    client, _, _ = binding
    for invalid in ({"auth_code": CODE}, {**PAYLOAD, "email": "alias@qq.com"},
                    {**PAYLOAD, "auth_code": CODE + " "}, {**PAYLOAD, "extra": CODE},
                    {**PAYLOAD, "auth_code": CODE * 8}, {**PAYLOAD, "auth_code": [CODE]}):
        response = await client.post(URL, json=invalid)
        assert response.status_code == 422 and CODE not in response.text
    broken = await client.post(URL, content='{"auth_code":"' + CODE,
                               headers={"Content-Type": "application/json"})
    assert broken.status_code == 422 and CODE not in broken.text
    assert (await client.post(URL, data=PAYLOAD)).status_code == 415
    assert (await client.post(URL, json=PAYLOAD, headers={"Origin": "https://example.org"})).status_code == 403
    assert (await client.post(URL, json=PAYLOAD, headers={"X-MailAgent": ""})).status_code == 403
    imap_client.assert_not_called()
    assert CODE not in caplog.text


@pytest.mark.parametrize("problem,status", [
    (imaplib.IMAP4.error(CODE), 400), (TimeoutError(CODE), 503),
    (imaplib.IMAP4.abort(CODE), 503), (None, 502),
])
async def test_mailbox_failure(binding, caplog, problem, status):
    client, _, box = binding
    box.login.side_effect = problem
    box.select.return_value = ("OK", [b"bad count"])
    response = await client.post(URL, json=PAYLOAD)
    assert response.status_code == status
    assert CODE not in response.text and CODE not in caplog.text
    assert (await client.get("/api/email-accounts")).json() == []


async def test_demo_never_connects(binding, imap_client):
    client, sessions, _ = binding
    async with sessions.begin() as db:
        db.add(EmailAccount(provider="demo", account_key="work", email="work@example.org",
                            auth_type="demo", credential_ciphertext=b"demo"))
    assert (await client.get("/api/email-accounts")).headers["x-mailagent-mode"] == "demo"
    assert (await client.post(URL, json=PAYLOAD)).status_code == 403
    imap_client.assert_not_called()


async def test_inbox_denied(binding):
    client, _, box = binding
    box.select.return_value = ("NO", [CODE.encode()])
    response = await client.post(URL, json=PAYLOAD)
    assert response.status_code == 400 and CODE not in response.text
    assert (await client.get("/api/email-accounts")).json() == []


@windows
async def test_concurrent_first_binding(binding, monkeypatch):
    client, _, _ = binding
    barrier = asyncio.Barrier(2)

    async def login(*args):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return 0

    monkeypatch.setattr("mailagent_desktop.adapters.imap.IMAPAdapter.inbox_count", login)
    responses = await asyncio.gather(client.post(URL, json=PAYLOAD), client.post(URL, json=PAYLOAD))
    assert sorted(r.status_code for r in responses) == [201, 409]
    assert (await client.get("/api/email-accounts")).json() == [SUMMARY]


@windows
async def test_reauthorization_and_rollback(binding, monkeypatch):
    client, sessions, _ = binding
    assert (await client.post(URL, json=PAYLOAD)).status_code == 201
    async with sessions.begin() as db:
        account = await db.get(EmailAccount, 1)
        account.status = "auth_required"
        account.binding_version += 1
    replacement = {**PAYLOAD, "auth_code": "replacement"}
    with monkeypatch.context() as patch:
        patch.setattr("mailagent_desktop.email_accounts.service.set_credential",
                      AsyncMock(side_effect=CredentialError(CODE)))
        response = await client.post(URL, json=replacement)
        assert response.status_code == 500 and CODE not in response.text
    async with sessions() as db:
        account = await db.get(EmailAccount, 1)
        assert (account.status, account.binding_version) == ("auth_required", 2)
    assert (await client.post(URL, json=replacement)).json() == SUMMARY
    async with sessions() as db:
        account = await db.get(EmailAccount, 1)
        assert (account.status, account.binding_version) == ("active", 3)
        assert await read_credential(db, 1) == SecretStr("replacement")


@windows
async def test_concurrent_change_rejects_stale_result(binding, monkeypatch):
    client, sessions, _ = binding
    assert (await client.post(URL, json=PAYLOAD)).status_code == 201
    async with sessions.begin() as db:
        account = await db.get(EmailAccount, 1)
        account.status = "auth_required"
        account.binding_version += 1

    async def change_while_waiting(*args):
        async with sessions.begin() as db:
            account = await db.get(EmailAccount, 1)
            account.binding_version += 1
        return 0

    monkeypatch.setattr("mailagent_desktop.adapters.imap.IMAPAdapter.inbox_count", change_while_waiting)
    assert (await client.post(URL, json=PAYLOAD)).status_code == 409
    async with sessions() as db:
        account = await db.get(EmailAccount, 1)
        assert (account.status, account.binding_version) == ("auth_required", 3)
