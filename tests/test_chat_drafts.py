import json
from uuid import uuid4

import pytest
from sqlalchemy import delete

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.models import AIGrant
from mailagent_desktop.assistant.tools import mail_tools
from mailagent_desktop.assistant.tools.chat_drafts import ChatDrafts, SPECS
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.drafts import DraftContent, create_draft, get_draft, list_drafts, update_draft
from mailagent_desktop.emails.models import Email
from test_mail_tools import invoke, sessions

pytestmark = pytest.mark.anyio


async def save(chat, version=0, body="正文", **target):
    return await chat.execute("save_draft", json.dumps(dict(
        version=version, subject="主题", body=body, **target)), 2)


async def read(chat, **target):
    return json.loads((await chat.execute("read_draft", json.dumps(target), 1)).content)


async def test_single_account_direct_new_and_retry(sessions):
    assert [item["function"]["name"] for item in SPECS] == ["read_draft", "save_draft"]
    request = uuid4()
    async with mail_tools(sessions, [1, 3]) as scope:
        chat = ChatDrafts(sessions, scope, request)
        await chat.prepare()
        assert (await read(chat))["version"] == 0
        first = await save(chat)
        draft_id = first.details["draft_id"]
        assert draft_id not in first.content and not json.loads(first.content)["sent"]
        assert (await get_draft(sessions, draft_id)).email_account_id == 1
        other = ChatDrafts(sessions, scope, request)
        await other.prepare()
        assert (await save(other)).details["draft_id"] == draft_id
        assert (await save(other, body="另一封")).details["draft_id"] != draft_id
        with pytest.raises(ToolError):
            await read(other, draft_ref=json.loads(first.content)["draft_ref"])
    with pytest.raises(PermissionError):
        await save(chat, body="已结束")


async def test_account_choices_and_bad_arguments(sessions):
    async with mail_tools(sessions, [1, 2, 3]) as scope:
        chat = ChatDrafts(sessions, scope, uuid4())
        prompt = await chat.prepare()
        choices = json.loads(prompt[prompt.index("["):])
        assert [a["email"] for a in choices] == ["private1@example.test", "private2@example.test"]
        ref = choices[1]["account_ref"]
        for target in [{}, dict(account_ref="A"+"0"*16), dict(original_ref="M"+"0"*16),
                       dict(account_ref=ref, original_ref="M"+"0"*16), dict(account_id=2),
                       dict(draft_id="a"*32), dict(account_ref=ref, to_addresses=["x@example.org"]),
                       dict(account_ref=ref, body=" "), dict(account_ref=ref, version=1)]:
            with pytest.raises(ToolError):
                await save(chat, **target)
        assert not await list_drafts(sessions)
        result = await save(chat, account_ref=ref)
        assert (await get_draft(sessions, result.details["draft_id"])).email_account_id == 2
        async with sessions.begin() as db:
            (await db.get(EmailAccount, 2)).binding_version += 1
        with pytest.raises(ToolError):
            await save(chat, account_ref=ref, body="重新绑定")


async def test_three_replies_and_edit_by_original(sessions):
    async with sessions.begin() as db:
        for i in (5, 6, 7):
            mail = await db.get(Email, i)
            mail.reply_headers_checked = True
            mail.reply_from = "robot@example.org"
            mail.reply_to = f"hr{i}@example.org"
    async with mail_tools(sessions, [1, 2]) as scope:
        chat = ChatDrafts(sessions, scope, uuid4())
        await chat.prepare()
        for i in (5, 6, 7):
            ref = json.loads((await invoke(scope, q=f"通知{i}")).content)["items"][0]["ref"]
            assert (await read(chat, original_ref=ref))["version"] == 0
            saved = await save(chat, original_ref=ref)
            draft = await get_draft(sessions, saved.details["draft_id"])
            assert draft.original_email_id == i and draft.content.to_addresses == (f"hr{i}@example.org",)
        assert scope.pinned is None and len(await list_drafts(sessions)) == 3
        with pytest.raises(ToolError):
            await save(chat, original_ref=ref)
        current = await read(chat, original_ref=ref)
        assert current["draft_ref"] == json.loads(saved.content)["draft_ref"]
        await save(chat, original_ref=ref, version=current["version"], body="改短")
        assert (await read(chat, draft_ref=current["draft_ref"]))["body"] == "改短"


async def test_card_version_conflict_and_access(sessions):
    original = DraftContent(body="原稿", to_addresses=("a@example.org",), cc=("b@example.org",))
    draft = await create_draft(sessions, original, account_id=1)
    foreign = await create_draft(sessions, original, account_id=2)
    async with mail_tools(sessions, [1]) as scope:
        chat = ChatDrafts(sessions, scope, uuid4())
        await chat.prepare()
        with pytest.raises(ToolError):
            await chat.register_draft(foreign.id)
        ref = await chat.register_draft(draft.id)
        assert await chat.card_refs([(2, draft.id), (3, foreign.id)]) == {2: ref, 3: None}
        with pytest.raises(ToolError):
            await save(chat, draft_ref=ref, version=1)
        assert (await read(chat, draft_ref=ref))["body"] == "原稿"
        await update_draft(sessions, draft.id, original.model_copy(update={"body": "手改"}), expected_version=1)
        for version in (1, 2):
            with pytest.raises(ToolError):
                await save(chat, draft_ref=ref, version=version)
        assert (await read(chat, draft_ref=ref))["body"] == "手改"
        await save(chat, draft_ref=ref, version=2)
        current = await get_draft(sessions, draft.id)
        assert current.version == 3
        assert current.content == original.model_copy(update={"subject": "主题", "body": "正文"})
        await read(chat, draft_ref=ref)
        async with sessions.begin() as db:
            await db.execute(delete(AIGrant))
        with pytest.raises(PermissionError):
            await save(chat, draft_ref=ref, version=3)
        assert (await get_draft(sessions, draft.id)).version == 3


async def test_changed_original_cannot_be_saved(sessions):
    async with mail_tools(sessions, [1]) as scope:
        chat = ChatDrafts(sessions, scope, uuid4())
        await chat.prepare()
        ref = json.loads((await invoke(scope, q="通知5")).content)["items"][0]["ref"]
        async with sessions.begin() as db:
            (await db.get(Email, 5)).ref = "M" + "a" * 16
        with pytest.raises(ToolError):
            await save(chat, original_ref=ref)
        assert not await list_drafts(sessions)
