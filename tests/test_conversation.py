import asyncio
import json

import pytest
from sqlalchemy import delete, func, select, update

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.models import AIGrant, ChatTurn, ChatTurnSource, ModelSettings
from mailagent_desktop.emails.models import Email
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.storage.database import utc_now
from test_chat import URL, frames, sdk, stream, tool
from test_summary import BODY, inbox, reply

pytestmark = pytest.mark.anyio


async def create(client):
    response = await client.post("/api/assistant/conversations", json={"account_ids": [1, 2]})
    assert response.status_code == 200 and response.json()["account_ids"] == [1]
    return response.json()["conversation_id"]


def ask(key, question, previous=None, n=1, card=None):
    return dict(account_ids=[1], question=question, follow=dict(
        conversation_id=key, request_id=f"{n:032x}", expected_last_turn_id=previous, card=card))


def choose(request):
    data = json.loads(request.content)
    assert not any(t["function"]["name"] == "select_sources" for t in data["tools"])
    last = data["messages"][-1]
    if last["role"] == "user":
        return tool("search_mail", '{"q":"面试"}')
    result = json.loads(last["content"])
    if "items" in result:
        items = result["items"]
        first = next(i for i in items if "周三" in (i["snippet"] or ""))
        other = next(i for i in items if i["ref"] != first["ref"])
        return stream((dict(content=f"面试邀请共两封[[{other['cite']}]][[{first['cite']}]]"), "stop"))
    raise AssertionError("unexpected tool")


async def test_history_across_topics_and_new_mail(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    calls = []

    def followup(request):
        messages = json.loads(request.content)["messages"]
        calls.append(messages)
        if len(calls) == 1:
            # 统一会话流保留首轮工具调用与结果，且跨轮格式不再是 history_pair JSON。
            roles = [m["role"] for m in messages]
            assert roles[:6] == ["system", "user", "assistant", "tool", "assistant", "user"]
            assert messages[2].get("tool_calls") and messages[3]["role"] == "tool"
            assert messages[4]["content"].startswith("面试邀请共两封")
            assert messages[5]["content"].endswith("毕业通知呢")
            assert messages[6]["content"] == "其他" or messages[6]["role"] == "assistant"
            assert messages[-2]["name"] == "turn_context"
            assert messages[-1]["content"].endswith("面试邀请里的第二封说什么")
            items = json.loads(messages[3]["content"])["items"]
            target = next(i["ref"] for i in items if "周三" in (i["snippet"] or ""))
            return tool("read_mail", json.dumps({"ref": target}))
        assert json.loads(messages[-1]["content"])["body"] == BODY
        return stream((dict(content="周三"), "stop"))

    factory.side_effect = [sdk(choose), MockModelClient(reply()), sdk(followup)]
    first = ask(key, "面试邀请")
    done = dict(frames(await client.post(URL, json=first)))["done"]
    assert len(done["cards"]) == 2 and done["cards"][1]["id"] == 1
    replay = dict(frames(await client.post(URL, json=first)))["done"]
    assert replay["turn_id"] == done["turn_id"] and replay["requests"] == 0
    async with sessions.begin() as db:
        db.add(Email(email_account_id=1, uid=1234, uid_validity=5, received_at=utc_now(), subject="面试新邮件"))
    second = ask(key, "毕业通知呢", done["turn_id"], 2)
    two = dict(frames(await client.post(URL, json=second)))["done"]
    assert not two["cards"]
    third = ask(key, "面试邀请里的第二封说什么", two["turn_id"], 3)
    events = dict(frames(await client.post(URL, json=third)))
    assert events["done"]["text"] == "周三"
    assert events["coverage"]["read"] == 1 and events["coverage"]["listed"] == 0
    assert events["sources"]["items"] == [] and factory.call_count == 3
    async with sessions() as db:
        first_search_items = json.loads(calls[0][3]["content"])["items"]
        email1_ref = (await db.get(Email, 1)).ref
        assert any(i["ref"] == email1_ref for i in first_search_items)
        assert await db.scalar(select(func.count()).select_from(ChatTurn)) == 3
        assert await db.scalar(select(func.count()).select_from(ChatTurnSource)) == 2


@pytest.mark.parametrize("bad", ["other", "expired", "version", "stale", "scope", "endpoint", "revoke"])
async def test_block_invalid_followup_before_model(inbox, bad):
    client, sessions, factory = inbox
    key = await create(client)
    factory.side_effect = [sdk(choose)]
    first = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]
    tid = first["turn_id"]
    data = ask(key, "哪里", tid, 2, {"turn_id": tid, "ordinal": 2})
    if bad == "other":
        data = ask(await create(client), "哪里", None, 2, {"turn_id": tid, "ordinal": 2})
    elif bad == "scope":
        data["account_ids"] = [1, 2]
    elif bad == "stale":
        data["follow"]["expected_last_turn_id"] = None
    else:
        async with sessions.begin() as db:
            if bad == "expired":
                await db.execute(delete(Email).where(Email.id == 1))
            elif bad == "version":
                await db.execute(update(Email).where(Email.id == 1).values(uid_validity=22))
            elif bad == "revoke":
                await db.execute(delete(AIGrant))
            else:
                await db.execute(update(ModelSettings).values(base_url="https://new.example.test"))
    events = frames(await client.post(URL, json=data))
    assert events[-1][1]["code"] in {"permission", "history"}
    assert factory.call_count == 1


async def test_duplicate_and_cancel_do_not_save_partial_turn(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    started = asyncio.Event()

    class Wait(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    factory.side_effect = [Wait()]
    data = ask(key, "问")
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(URL, json=data))
        await started.wait()
        assert (await client.post(URL, json=data)).status_code == 409
        state = client._transport.app.state
        await client.post(URL + "/cancel", json={"run_id": next(iter(state.running_agents))})
        assert frames(await task)[-1][1]["code"] == "cancelled"
        assert not state.busy_conversations
    async with sessions() as db:
        assert not await db.scalar(select(ChatTurn))


async def test_trim_keeps_recent_pairs(monkeypatch):
    monkeypatch.setattr(context, "INPUT_BYTES", 600)
    messages = [{"role": "system", "content": "规则"}, {"role": "user", "content": "旧问题"},
                {"role": "assistant", "content": "大" * 200}, {"role": "user", "content": "新问题"},
                {"role": "assistant", "content": "新回答"}, {"role": "user", "content": "追问"}]
    assert context.fit_context(messages, []) == [messages[0], context.NOTICE, *messages[-3:]]


async def test_pin_keeps_shared_prefix(inbox):
    client, _, factory = inbox
    key = await create(client)
    models = [MockModelClient(reply()) for _ in range(3)]
    factory.side_effect = [sdk(choose), *models]
    tid = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]["turn_id"]
    prev = tid
    requests = []
    for idx, ordinal in enumerate((None, 1, 2), 2):
        card = {"turn_id": tid, "ordinal": ordinal} if ordinal else None
        result = dict(frames(await client.post(URL, json=ask(key, "几点", prev, idx, card))))
        assert "done" in result
        prev = result["done"]["turn_id"]
        requests.append(models[idx - 2].requests[0])
    plain, one, two = requests
    # 同一会话内，无论是否点选卡片，system 和 tools 必须字节级完全一致，且历史前缀严格只追加。
    assert plain["tools"] == one["tools"] == two["tools"]
    assert plain["messages"][0] == one["messages"][0] == two["messages"][0]
    assert plain["messages"][:5] == one["messages"][:5] == two["messages"][:5]
    assert one["messages"][-2]["name"] == "pinned_mail"
    assert two["messages"][-2]["name"] == "pinned_mail"
    assert one["messages"][-2]["content"] != two["messages"][-2]["content"]
    assert one["messages"][-2]["content"] not in one["messages"][0]["content"]
    assert two["messages"][-2]["content"] not in two["messages"][0]["content"]


async def test_pin_stays_with_question_under_budget_pressure(monkeypatch):
    system = {"role": "system", "content": "规则"}
    history = [{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "旧回答" * 1000}]
    question = [{"role": "user", "name": "pinned_mail", "content": "M0123456789abcdef"},
                {"role": "user", "content": "几点"}]
    call = {"role": "assistant", "tool_calls": [{"id": "read"}]}
    result = {"role": "tool", "tool_call_id": "read", "content": "x" * 80}
    required = [system, context.NOTICE, *question, call, result]
    monkeypatch.setattr(context, "INPUT_BYTES", context.request_size(required, []))
    messages = [system, *history, *question, call]
    assert context.tool_content_budget(messages, []) == 80
    assert context.fit_context([*messages, result], []) == required


async def test_pin_keeps_other_references_available(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    calls = []

    def pinned(request):
        messages = json.loads(request.content)["messages"]
        items = json.loads(messages[3]["content"])["items"]
        b = messages[-2]["content"] if messages[-2].get("name") == "pinned_mail" else next(m["content"] for m in messages if m.get("name") == "pinned_mail")
        a = next(i["ref"] for i in items if i["ref"] != b and "周三" not in (i["snippet"] or ""))
        if not calls:
            assert b not in messages[0]["content"]
            assert messages[-3]["name"] == "turn_context"
            assert messages[-2] == {"role": "user", "name": "pinned_mail", "content": b}
            assert messages[-1]["content"].endswith("哪一天")
        calls.append(1)
        if len(calls) == 1:
            return tool("read_mail", json.dumps({"ref": a}))
        if len(calls) == 2:
            assert "body" in json.loads(messages[-1]["content"])
            return tool("read_mail", json.dumps({"ref": b}))
        assert json.loads(messages[-1]["content"])["body"] == BODY
        return stream((dict(content="周三"), "stop"))

    factory.side_effect = [sdk(choose), sdk(pinned)]
    tid = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]["turn_id"]
    data = ask(key, "哪一天", tid, 2, {"turn_id": tid, "ordinal": 2})
    events = dict(frames(await client.post(URL, json=data)))
    assert events["done"]["text"] == "周三"
    assert events["coverage"]["read"] == 1  # 第一封正文为空


async def test_seventh_previous_turn_can_be_pinned(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    factory.side_effect = [sdk(choose)] + [MockModelClient(reply()) for _ in range(6)]
    first = tid = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]["turn_id"]
    for n in range(2, 8):
        body = ask(key, str(n), tid, n)
        tid = dict(frames(await client.post(URL, json=body)))["done"]["turn_id"]
    data = ask(key, "几点", tid, 8, {"turn_id": first, "ordinal": 1})
    model = MockModelClient(reply())
    factory.side_effect = [model]
    events = dict(frames(await client.post(URL, json=data)))
    messages = model.requests[0]["messages"]
    # system + Turn1(user, assistant tc, tool, assistant) + Turn2..7(6*2) + turn_context + pinned_mail + question = 20
    assert len(messages) == 20
    assert messages[-3]["name"] == "turn_context"
    assert messages[-2]["name"] == "pinned_mail"
    first_items = json.loads(messages[3]["content"])["items"]
    assert any(i["ref"] == messages[-2]["content"] for i in first_items)
    page = (await client.get(HISTORY + "/" + key)).json()
    assert page["history_budget"] == events["done"]["history_budget"] == 65536
    assert page["turns"][-1]["history_bytes"] == events["done"]["history_bytes"]


HISTORY = "/api/assistant/conversations"


async def test_restore_and_delete_across_restart(inbox):
    from mailagent_desktop.web.app import create_app
    from test_summary import ORIGIN
    import httpx

    client, sessions, factory = inbox
    key = await create(client)
    assert (await client.get(HISTORY)).json() == []
    factory.side_effect = [sdk(choose), MockModelClient(reply()), MockModelClient(reply())]
    done = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]
    second = await create(client)
    await client.post(URL, json=ask(second, "毕业"))
    app = create_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}
    ) as browser:
        rows = (await browser.get(HISTORY)).json()
        assert [r["title"] for r in rows] == ["毕业", "面试"]
        path = HISTORY + "/" + key
        page = (await browser.get(path)).json()
        turn, = page["turns"]
        assert turn["id"] == done["turn_id"] and page["account_ids"] == [1]
        assert [c["id"] for c in turn["cards"]] == [c["id"] for c in done["cards"]]
        assert "request_id" not in turn and BODY not in str(page) and factory.call_count == 2
        data = ask(key, "再问", turn["id"], 2)
        assert "done" in dict(frames(await browser.post(URL, json=data)))
        assert (await browser.get(HISTORY)).json()[0]["conversation_id"] == key
        async with sessions.begin() as db:
            await db.execute(update(Email).where(Email.id == 1).values(uid=345))
        assert (await browser.get(path)).json()["turns"][0]["cards"][1] is None
        assert (await browser.delete(path)).status_code == 200
        assert (await browser.get(path)).status_code == 404
        assert (await browser.delete(path)).status_code == 200
        assert (await browser.get(HISTORY + "/" + second)).json()["turns"][0]["question"] == "毕业"
        async with sessions() as db:
            assert await db.get(Email, 1)
            assert not await db.scalar(select(ChatTurnSource))
            assert not await db.scalar(select(ChatTurn).where(ChatTurn.conversation_id == key))


async def test_page_old_history_and_revoke(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    path = HISTORY + "/" + key
    factory.side_effect = [MockModelClient(reply()) for _ in range(11)]
    tid = None
    for n in range(1, 12):
        tid = dict(frames(await client.post(URL, json=ask(key, str(n), tid, n))))["done"]["turn_id"]
    page = (await client.get(path)).json()
    assert page["has_more"] and [t["question"] for t in page["turns"]] == [str(i) for i in range(2, 12)]
    old = (await client.get(path, params={"before": page["turns"][0]["id"]})).json()
    assert not old["has_more"] and [t["question"] for t in old["turns"]] == ["1"]
    async with sessions.begin() as db:
        await db.execute(delete(AIGrant))
    assert (await client.get(path)).status_code == 403
    assert (await client.delete(path)).status_code == 200
    assert (await client.get(HISTORY)).json() == []


async def test_delete_stops_active_and_prevents_late_write(inbox):
    client, sessions, factory = inbox
    key = await create(client)
    started = asyncio.Event()

    class Waiting(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    waiting = Waiting()
    factory.side_effect = [MockModelClient(reply()), waiting]
    tid = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]["turn_id"]
    data = ask(key, "时间", tid, 2)
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(URL, json=data))
        await started.wait()
        assert (await client.delete(HISTORY + "/" + key)).status_code == 200
        assert waiting.closed and frames(await task)[-1][1]["code"] == "cancelled"
    assert frames(await client.post(URL, json=data))[-1][1]["code"] == "history"
    assert factory.call_count == 2
    assert not client._transport.app.state.busy_conversations
    assert not client._transport.app.state.deleting_conversations
    async with sessions() as db:
        assert not await db.scalar(select(ChatTurn))


async def test_oversized_history_keeps_version_replay_and_allows_explicit_pin(inbox, monkeypatch):
    from mailagent_desktop.assistant import context_manager, history

    client, sessions, factory = inbox
    model = MockModelClient(reply())
    factory.side_effect = [sdk(choose), model]
    key = await create(client)
    first = ask(key, "面试")
    tid = dict(frames(await client.post(URL, json=first)))["done"]["turn_id"]
    monkeypatch.setattr(history, "HISTORY_BYTES", 1)
    monkeypatch.setattr(context_manager, "HISTORY_MAX_TOKENS", 1)
    assert dict(frames(await client.post(URL, json=first)))["done"]["requests"] == 0
    stale = ask(key, "几点", None, 2)
    assert frames(await client.post(URL, json=stale))[-1][1]["code"] == "history"
    pinned = ask(key, "几点", tid, 2, {"turn_id": tid, "ordinal": 1})
    assert "done" in dict(frames(await client.post(URL, json=pinned)))
    system, turn_ctx, selected, question = model.requests[0]["messages"]
    assert turn_ctx["name"] == "turn_context"
    assert selected["name"] == "pinned_mail" and selected["content"] not in system["content"]
    assert question["content"].endswith("几点")
    assert factory.call_count == 2
    assert len((await client.get(HISTORY + "/" + key)).json()["turns"]) == 2


async def test_pinned_mail_allows_new_and_other_draft_edits(inbox):
    from mailagent_desktop.emails.drafts import get_draft
    client, sessions, factory = inbox
    key = await create(client)
    replies = iter(["第一封正文", "第二封正文", None])

    def compose(request):
        body = next(replies)
        if not body:
            return stream((dict(content="已起草"), "stop"))
        return tool("save_draft", json.dumps(dict(subject="新信", body=body, version=0)))

    def shorten(request):
        messages = json.loads(request.content)["messages"]
        # 统一流中直接保留上一轮 save_draft 工具结果（草稿正文已在落库时擦除，draft_ref 跨轮稳定）。
        draft_results = [json.loads(m["content"]) for m in messages if m["role"] == "tool" and "draft_ref" in m["content"]]
        assert len(draft_results) >= 2
        assert "第二封正文" not in json.dumps(draft_results[:2], ensure_ascii=False)
        target_ref = draft_results[1]["draft_ref"]
        assert target_ref.startswith("D")
        last = messages[-1]
        if last["role"] == "user":
            return tool("read_draft", json.dumps(dict(draft_ref=target_ref)))
        data = json.loads(last["content"])
        if data.get("saved"):
            return stream((dict(content="已改短"), "stop"))
        assert data["body"] == "第二封正文"
        return tool("save_draft", json.dumps(dict(draft_ref=target_ref, version=1, subject="新信", body="短")))

    factory.side_effect = [sdk(choose), sdk(compose), sdk(shorten)]
    tid = dict(frames(await client.post(URL, json=ask(key, "面试"))))["done"]["turn_id"]
    pin = dict(turn_id=tid, ordinal=2)
    events = frames(await client.post(URL, json=ask(key, "写两封独立新信", tid, 2, pin)))
    assert [d["ordinal"] for e, d in events if e == "draft_saved"] == [1, 2]
    second = dict(events)["done"]
    data = ask(key, "把第二封改短", second["turn_id"], 3, pin)
    third = dict(frames(await client.post(URL, json=data)))["done"]
    assert third["draft_id"] == second["drafts"][1]["draft_id"]
    assert (await get_draft(sessions, third["draft_id"])).content.body == "短"
    assert dict(frames(await client.post(URL, json=data)))["done"]["drafts"] == third["drafts"]
