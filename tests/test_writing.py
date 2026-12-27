import json
import os
from uuid import uuid4

import pytest

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.drafts import DraftContent, create_draft, get_draft, list_drafts, update_draft
from mailagent_desktop.emails.models import Email
from test_chat import URL, frames, sdk, stream, tool
from test_summary import inbox

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")]

LOAD = ("load_skill", {"name": "email-writing"})
READ = ("read_draft", {})
SAVE = ("save_draft", {"version": 0, "subject": "确认时间", "body": "您好，周三可以参加。"})


def request(mode="new", **target):
    return dict(account_ids=[1], question="帮我起草回复", writing=dict(
        mode=mode, request_id=str(uuid4()), account_id=1, **target))


def script(factory, *calls):
    requests = []

    def respond(req):
        index = len(requests)
        requests.append(json.loads(req.content))
        if index < len(calls):
            name, args = calls[index]
            return tool(name, json.dumps(args))
        return stream((dict(content="处理完成"), "stop"))

    factory.side_effect = [sdk(respond)]
    return requests


async def test_new_and_replay(inbox):
    client, sessions, factory = inbox
    data = request()
    for _ in range(2):
        requests = script(factory, LOAD, READ, SAVE)
        events = frames(await client.post(URL, json=data))
        assert "done" in dict(events), events
        receipt = dict(events)["draft_saved"]
        assert receipt["version"] == 1
        assert {t["function"]["name"] for t in requests[0]["tools"]} == {
            "load_skill", "read_draft", "save_draft"}
        assert "email-writing" in requests[0]["messages"][0]["content"]
        assert receipt["draft_id"] not in str(requests)
        assert "周三可以参加" not in str(events)
    assert len(await list_drafts(sessions)) == 1
    assert (await get_draft(sessions, receipt["draft_id"])).content.body == SAVE[1]["body"]


async def test_reply_pinned_to_original(inbox):
    client, sessions, factory = inbox
    async with sessions.begin() as db:
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = True
        mail.reply_from = "robot@example.org"
        mail.reply_to = "hr@example.org"
        ref = mail.ref
    requests = script(factory, LOAD, READ, ("read_mail", {"ref": ref}), SAVE)
    events = frames(await client.post(URL, json=request("reply", original_email_id=1)))
    assert "draft_saved" in dict(events), events
    draft = await get_draft(sessions, dict(events)["draft_saved"]["draft_id"])
    assert draft.content.to_addresses == ("hr@example.org",)
    assert draft.original_email_id == draft.email_account_id == 1
    assert "hr@example.org" not in str(requests)
    assert ref in requests[2]["messages"][-1]["content"]
    assert "面试改至周三" in requests[3]["messages"][-1]["content"]


async def test_edit_keeps_addresses(inbox):
    client, sessions, factory = inbox
    content = DraftContent(body="手写内容", to_addresses=("a@test.org",), cc=("b@test.org",))
    old = await create_draft(sessions, content, account_id=1)
    requests = script(factory, LOAD, READ, ("save_draft", dict(SAVE[1], version=1)))
    events = frames(await client.post(URL, json=request("edit", draft_id=old.id, expected_version=1)))
    assert dict(events)["draft_saved"] == dict(draft_id=old.id, version=2)
    assert "手写内容" in requests[2]["messages"][-1]["content"]
    assert "a@test.org" not in str(requests)
    current = await get_draft(sessions, old.id)
    assert current.content.to_addresses == content.to_addresses and current.content.cc == content.cc


@pytest.mark.parametrize("calls", [
    (READ, SAVE), (LOAD, SAVE), (LOAD, READ, ("save_draft", dict(SAVE[1], account_id=2))),
    (LOAD, READ, ("save_draft", dict(SAVE[1], to_addresses=["stranger@test.org"]))),
    (LOAD, READ, ("save_draft", dict(SAVE[1], version=2))),
])
async def test_no_write_on_invalid_tool_sequence(inbox, calls):
    client, sessions, factory = inbox
    script(factory, *calls)
    result = dict(frames(await client.post(URL, json=request())))
    assert result["error"]["code"] == "tool" and "draft_saved" not in result
    assert not await list_drafts(sessions)


async def test_unified_and_unauthorized_target(inbox):
    client, sessions, factory = inbox
    requests = script(factory, LOAD, READ, SAVE)
    data = request()
    del data["writing"]
    result = dict(frames(await client.post(URL, json=data)))
    assert result["done"]["draft_id"] and len(await list_drafts(sessions)) == 1
    assert "email-writing" in requests[0]["messages"][0]["content"]
    assert "save_draft" in str(requests[0]["tools"])
    script(factory)
    data = request("reply", original_email_id=2)
    data["writing"]["account_id"] = 2
    assert dict(frames(await client.post(URL, json=data)))["error"]["code"] == "permission"
    assert len(await list_drafts(sessions)) == 1


@pytest.mark.parametrize("change", ["binding", "edit"])
async def test_race_during_generation(inbox, change):
    client, sessions, factory = inbox
    draft = await create_draft(sessions, DraftContent(body="旧稿"), account_id=1)
    calls = iter([LOAD, READ])

    async def respond(req):
        if action := next(calls, None):
            return tool(action[0], json.dumps(action[1]))
        if change == "edit":
            await update_draft(sessions, draft.id, DraftContent(body="新手改"), expected_version=1)
        else:
            async with sessions.begin() as db:
                (await db.get(EmailAccount, 1)).binding_version += 1
        return tool("save_draft", json.dumps(dict(SAVE[1], version=1)))

    factory.side_effect = [sdk(respond)]
    result = dict(frames(await client.post(URL, json=request("edit", draft_id=draft.id, expected_version=1))))
    assert result["error"]["code"] == "draft", result
    current = await get_draft(sessions, draft.id)
    assert current.content.body == ("新手改" if change == "edit" else "旧稿")


async def test_reply_requires_original_read_and_existing_reply_requires_edit(inbox):
    client, sessions, factory = inbox
    async with sessions.begin() as db:
        mail = await db.get(Email, 1)
        mail.reply_headers_checked = True
        mail.reply_from = "sender@example.org"
    script(factory, LOAD, READ, SAVE)
    result = dict(frames(await client.post(URL, json=request("reply", original_email_id=1))))
    assert result["error"]["code"] == "tool"
    assert not await list_drafts(sessions)
    old = await create_draft(sessions, DraftContent(body="保留手改"), original_email_id=1)
    script(factory, LOAD, READ, SAVE)
    result = dict(frames(await client.post(URL, json=request("reply", original_email_id=1))))
    assert result["error"]["code"] == "draft"
    assert await get_draft(sessions, old.id) == old


async def test_no_implicit_save_or_send(inbox):
    client, sessions, factory = inbox
    script(factory, LOAD, READ)
    result = dict(frames(await client.post(URL, json=request())))
    assert "未保存" in result["done"]["text"]
    assert "draft_saved" not in result
    assert not await list_drafts(sessions)
    assert (await client.post(URL, json=request("edit", draft_id="a"*32))).status_code == 422


async def test_editor_preview_uses_latest_user_edit_and_only_returns_proposal(inbox):
    client, sessions, factory = inbox
    draft = await create_draft(sessions, DraftContent(body="旧内容"), account_id=1)
    latest = await update_draft(sessions, draft.id, DraftContent(
        body="请问需要携带哪些材料？", to_addresses=("private@example.org",)), expected_version=1)
    requests = script(factory, LOAD, READ, ("save_draft", dict(SAVE[1], version=2)))
    data = request("edit", draft_id=draft.id, expected_version=2, editor_preview=True,
                   prior_requests=["给老师写信，语气正式"])
    events = dict(frames(await client.post(URL, json=data)))
    assert events["done"]["draft_proposal"] == dict(SAVE[1], version=2)
    assert "draft_saved" not in events
    payload = json.loads(requests[2]["messages"][-1]["content"])
    assert payload["prior_requests"] == data["writing"]["prior_requests"]
    assert payload["body"] == latest.content.body and "private@example.org" not in str(requests)
    assert await get_draft(sessions, draft.id) == latest
    data["writing"]["prior_requests"] = ["过多"] * 5
    assert (await client.post(URL, json=data)).status_code == 422


async def test_editor_preview_does_not_commit_on_model_interruption(inbox):
    client, sessions, factory = inbox
    calls = iter([LOAD, READ, SAVE])

    def respond(req):
        if action := next(calls, None):
            return tool(action[0], json.dumps(action[1]))
        return stream((dict(content="未完成"), "length"))

    factory.side_effect = [sdk(respond)]
    events = dict(frames(await client.post(URL, json=request(editor_preview=True))))
    assert "draft_saved" not in events and "draft_proposal" not in events.get("done", {})
    assert not await list_drafts(sessions)
