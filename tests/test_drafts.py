import asyncio
import os
from uuid import uuid4

import httpx
import sqlite3

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.drafts import (
    DraftConflict, DraftContent, DraftProtectionError, create_draft, delete_draft, draft_page,
    get_draft, list_drafts, update_draft,
)
from mailagent_desktop.emails.models import Email, EmailDraft
from mailagent_desktop.storage.database import create_engine, upgrade_database, utc_now
from mailagent_desktop.storage.secrets import CredentialError

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")]
TEXT = DraftContent(to_addresses=("recipient@example.org",), cc=("copy@example.org",),
                    subject="未发表的主题", body="仅用于草稿测试的正文🔒")


@pytest.fixture
async def drafts(tmp_path):
    path = tmp_path / "drafts.sqlite3"
    upgrade_database(path)
    engine = create_engine(path)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions.begin() as db:
            for key in ("a", "b"):
                db.add(EmailAccount(provider="qq", email=f"{key}@example.org", account_key=key,
                                    auth_type="app_password", credential_ciphertext=b"test"))
            await db.flush()
            db.add(Email(email_account_id=1, uid_validity=5, uid=7, received_at=utc_now()))
        yield sessions, path
    finally:
        await engine.dispose()


async def test_encrypted_reopen_and_edit(drafts):
    sessions, path = drafts
    empty = await create_draft(sessions, DraftContent())
    other = await create_draft(sessions, DraftContent())
    assert empty.id != other.id
    saved = await update_draft(sessions, empty.id, TEXT, expected_version=1, account_id=2)
    assert saved.version == 2 and saved.binding_version == 1
    with pytest.raises(DraftConflict):
        await update_draft(sessions, empty.id, DraftContent(), expected_version=1)
    assert saved.created_at == empty.created_at
    assert saved.updated_at >= empty.created_at
    assert TEXT.body not in repr(saved)
    with sqlite3.connect(path) as db:
        binary, = db.execute("SELECT ciphertext FROM email_drafts WHERE id=?", (empty.id,)).fetchone()
        for value in (*TEXT.to_addresses, *TEXT.cc, TEXT.subject, TEXT.body):
            assert value.encode() not in binary
    engine = create_engine(path)
    try:
        assert await get_draft(async_sessionmaker(engine), saved.id) == saved
    finally:
        await engine.dispose()
    assert [r.id for r in await list_drafts(sessions, account_id=2)] == [saved.id]
    assert not await list_drafts(sessions, account_id=1)
    assert len(await list_drafts(sessions, offset=1, limit=1)) == 1
    with pytest.raises(DraftConflict):
        await delete_draft(sessions, saved.id, expected_version=1)
    await delete_draft(sessions, saved.id, expected_version=2)
    assert await get_draft(sessions, saved.id) is None
    with pytest.raises(DraftConflict):
        await update_draft(sessions, saved.id, TEXT, expected_version=2)


async def test_reply_identity_and_account_removal(drafts):
    sessions, _ = drafts
    with pytest.raises(DraftConflict):
        await create_draft(sessions, TEXT, original_email_id=1, account_id=2)
    with pytest.raises(DraftConflict):
        await create_draft(sessions, TEXT, original_email_id=9)
    reply = await create_draft(sessions, TEXT, original_email_id=1)
    assert reply.email_account_id == 1 and reply.is_reply
    assert await create_draft(sessions, DraftContent(), original_email_id=1) == reply
    with pytest.raises(DraftConflict):
        await update_draft(sessions, reply.id, TEXT, expected_version=1, account_id=2)
    independent = await create_draft(sessions, TEXT, account_id=2)
    async with sessions.begin() as db:
        await db.execute(delete(EmailAccount).where(EmailAccount.id == 1))
    assert await get_draft(sessions, reply.id) is None
    assert await get_draft(sessions, independent.id) == independent


async def test_recover_after_rebind_or_missing_original(drafts):
    sessions, _ = drafts
    reply = await create_draft(sessions, TEXT, original_email_id=1)
    async with sessions.begin() as db:
        (await db.get(EmailAccount, 1)).binding_version += 1
    with pytest.raises(DraftConflict):
        await update_draft(sessions, reply.id, DraftContent(), expected_version=1)
    assert await get_draft(sessions, reply.id) == reply
    async with sessions.begin() as db:
        await db.execute(delete(Email))
    recovered = await get_draft(sessions, reply.id)
    assert recovered.is_reply and recovered.original_email_id is None and recovered.content == TEXT
    with pytest.raises(DraftConflict):
        await update_draft(sessions, reply.id, TEXT, expected_version=1)


async def test_encryption_failure_and_misplaced_ciphertext(drafts, monkeypatch):
    sessions, _ = drafts
    first = await create_draft(sessions, TEXT)
    second = await create_draft(sessions, DraftContent())

    from mailagent_desktop.storage.secrets import dpapi

    def fail(data, context, *, protect):
        if protect:
            raise CredentialError
        return dpapi(data, context, protect=False)

    with monkeypatch.context() as patch:
        patch.setattr("mailagent_desktop.emails.drafts.dpapi", fail)
        with pytest.raises(DraftProtectionError):
            await update_draft(sessions, first.id, DraftContent(), expected_version=1)
        with pytest.raises(DraftProtectionError):
            await create_draft(sessions, TEXT)
    assert await get_draft(sessions, first.id) == first
    async with sessions.begin() as db:
        row = await db.get(EmailDraft, second.id)
        row.ciphertext = await db.scalar(select(EmailDraft.ciphertext).where(EmailDraft.id == first.id))
    assert len(await list_drafts(sessions)) == 2
    with pytest.raises(DraftProtectionError):
        await get_draft(sessions, second.id)
    with pytest.raises(DraftProtectionError):
        await update_draft(sessions, second.id, TEXT, expected_version=1)
    assert all(item.version == 1 for item in await list_drafts(sessions))


async def test_concurrent_autosave_api(drafts):
    from mailagent_desktop.web.app import create_app

    app = create_app()
    app.state.sessions, _ = drafts
    origin = "http://127.0.0.1:8765"
    url = "/api/drafts"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                 headers={"Origin": origin, "X-MailAgent": "desktop"}) as client:
        payload = {"request_id": str(uuid4()), "content": TEXT.model_dump()}
        a, b = await asyncio.gather(*(client.post(url, json=payload) for _ in range(2)))
        assert a.status_code == b.status_code == 200
        assert a.json() == b.json()
        assert (await client.post(url, json={**payload, "request_id": str(uuid4())})).json()["id"] != a.json()["id"]
        path = url + "/" + a.json()["id"]
        assert (await client.get(path)).json() == a.json()
        assert (await client.put(path, json={"expected_version": 1, "content": {}})).status_code == 422
        responses = await asyncio.gather(*(client.put(path, json={
            "expected_version": 1, "content": {**TEXT.model_dump(), "body": body},
        }) for body in ("用户修改", "另一窗口")))
        saved, stale = sorted(responses, key=lambda item: item.status_code)
        assert saved.status_code == 200 and saved.json()["version"] == 2
        assert stale.status_code == 409 and stale.json()["detail"]["current"] == saved.json()
        assert (await client.post(url, json=payload)).status_code == 409
        assert (await client.delete(path + "?expected_version=1")).status_code == 409
        assert (await client.delete(path + "?expected_version=2")).status_code == 204
        assert (await client.post(url, json=payload)).status_code == 409
        assert (await client.put(path, json={"expected_version": 2, "content": payload["content"]})).status_code == 409
        assert (await client.get(path)).status_code == 404

        requests = [{**payload, "original_email_id": 1, "request_id": str(uuid4()),
                     "content": {**TEXT.model_dump(), "body": body}} for body in ("第一份", "第二份")]
        responses = await asyncio.gather(*(client.post(url, json=item) for item in requests))
        saved, stale = sorted(responses, key=lambda item: item.status_code)
        assert saved.status_code == 200 and stale.status_code == 409
        assert stale.json()["detail"]["current"] == saved.json()
        assert len(await list_drafts(app.state.sessions, account_id=1)) == 1
        assert (await client.delete(url + "/" + saved.json()["id"] + "?expected_version=1")).status_code == 204
        for item in requests:
            assert (await client.post(url, json=item)).status_code == 409
        assert not await list_drafts(app.state.sessions, account_id=1)


async def test_draft_page_paging_and_isolated_failures(drafts):
    sessions, _ = drafts
    first = await create_draft(sessions, TEXT)
    for _ in range(20):
        await create_draft(sessions, TEXT, account_id=1)
    page = await draft_page(sessions, account_id=None, page=1)
    assert page.total == 21 and len(page.items) == 20
    assert TEXT.body not in page.model_dump_json()
    assert page.items[0].subject == TEXT.subject
    assert page.items[0].recipient == TEXT.to_addresses[0]
    assert (await draft_page(sessions, account_id=None, page=2)).items[0].id == first.id
    await delete_draft(sessions, first.id, expected_version=1)
    assert (await draft_page(sessions, account_id=None, page=2)).page == 1
    async with sessions.begin() as db:
        (await db.get(EmailDraft, page.items[0].id)).ciphertext = b"bad"
        (await db.get(EmailAccount, 1)).binding_version += 1
    page = await draft_page(sessions, account_id=1, page=1)
    assert page.items[0].unreadable and not page.items[0].subject
    assert page.items[1].needs_review and page.items[1].subject == TEXT.subject
    assert not (await draft_page(sessions, account_id=2, page=1)).items


async def test_one_encrypted_ai_undo_and_manual_invalidation(drafts):
    from mailagent_desktop.emails.drafts import undo_ai_edit
    sessions, path = drafts
    draft = await create_draft(sessions, TEXT, account_id=1)
    assert not draft.can_undo
    first = TEXT.model_copy(update={"body": "第一次修改"})
    for version, content in enumerate([first, TEXT], 1):
        saved = await update_draft(sessions, draft.id, content, expected_version=version, ai_edit=True)
        assert saved.can_undo
    assert (await get_draft(sessions, draft.id)).can_undo
    with sqlite3.connect(path) as db:
        snapshot = db.execute("select undo_ciphertext from email_drafts").fetchone()[0]
        assert snapshot and first.body.encode() not in snapshot
    with pytest.raises(DraftConflict):
        await undo_ai_edit(sessions, draft.id, expected_version=2)
    restored = await undo_ai_edit(sessions, draft.id, expected_version=3)
    assert restored.content == first and not restored.can_undo and restored.version == 4
    with pytest.raises(DraftConflict):
        await undo_ai_edit(sessions, draft.id, expected_version=4)
    await update_draft(sessions, draft.id, TEXT, expected_version=4, ai_edit=True)
    manual = await update_draft(sessions, draft.id, first, expected_version=5)
    assert not manual.can_undo
    with pytest.raises(DraftConflict):
        await undo_ai_edit(sessions, draft.id, expected_version=6)
