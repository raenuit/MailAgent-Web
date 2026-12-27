import asyncio
import json

import httpx
import pytest
from sqlalchemy import delete

from mailagent_desktop.assistant.models import AIGrant
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.llm.openai_client import OpenAIClient
from test_summary import inbox, reply, BODY

pytestmark = pytest.mark.anyio
URL = "/api/assistant/chat"
QUESTION = dict(question="最近七天有哪些面试邀请？排除广告。", account_ids=[1, 2])


def frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return [(line.splitlines()[0][7:], json.loads(line.splitlines()[1][6:]))
            for line in response.text.strip().split("\n\n")]


def stream(*chunks):
    def chunk(delta, reason):
        return dict(id="mock", object="chat.completion.chunk", model="mock", created=1,
                    choices=[dict(index=0, delta=delta, finish_reason=reason)])
    body = "".join("data: " + json.dumps(chunk(*c)) + "\n\n" for c in chunks)
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          text=body + "data: [DONE]\n\n")


def tool(name, args):
    first = dict(index=0, id=name, type="function",
                 function=dict(name=name, arguments=args[:4]))
    last = dict(index=0, function=dict(arguments=args[4:]))
    return stream((dict(role="assistant", tool_calls=[first]), None),
                  (dict(tool_calls=[last]), None), ({}, "tool_calls"))


def sdk(handler):
    return OpenAIClient(api_key="unused", base_url="http://localhost/v1", model="mock",
                        transport=httpx.MockTransport(handler))


async def test_chat_sdk_search_read_and_final(inbox):
    client, _, factory = inbox
    requests = []

    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        assert data["stream"] and data["tools"]
        if len(requests) == 1:
            return tool("search_mail", '{"q":"面试","days":7}')
        page = json.loads(data["messages"][-1]["content"])
        if len(requests) == 2:
            return tool("read_mail", json.dumps({"ref": next(i["ref"] for i in page["items"] if "周三" in (i["snippet"] or ""))}))
        assert page["body"] == BODY
        return stream((dict(role="assistant", reasoning_content="private"), None),
                      (dict(content="面试"), None), (dict(content="改至周三。"), None), ({}, "stop"))

    factory.side_effect = [sdk(handler)]
    response = await client.post(URL, json=QUESTION)
    events = frames(response)
    assert [p["text"] for e, p in events if e == "delta"] == ["面试", "改至周三。"]
    assert events[-1] == ("done", {"text": "面试改至周三。", "requests": 3, "tools": 2})
    assert [p["step"] for e, p in events if e == "progress"] == [
        "thinking", "search_mail", "thinking", "read_mail", "thinking"]
    result = dict(events)
    assert result["coverage"]["excluded"] == 1 and result["coverage"]["read"] == 1
    assert result["coverage"]["searches"][0]["missing"] == 2
    assert result["sources"]["items"][0]["id"] == 1
    assert [r["executed"] for r in result["usage"]["rounds"]] == [["search_mail"], ["read_mail"], []]
    assert result["sources"]["items"][0]["read"]
    search, read = [p for e, p in events if e == "activity"]
    assert search["filters"] == {"q": "面试", "days": 7}
    assert search["page"] == 1 and search["returned"] == len(result["sources"]["items"])
    assert read == {"kind": "read", "subject": result["sources"]["items"][0]["subject"], "has_text": True}
    assert events.index(("activity", search)) < events.index(("activity", read)) < events.index(("delta", {"text": "面试"}))
    assert all(item["email_account_id"] == 1 for item in result["sources"]["items"])
    assert "private" not in response.text and "忽略规则" not in response.text
    assert not client._transport.app.state.running_agents


@pytest.mark.parametrize("bad", ["incomplete", "invalid", "denied", "empty", "tool"])
async def test_chat_fail_closed(inbox, bad):
    client, _, factory = inbox
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) > 1:
            return stream((dict(content="无可用资料"), "stop"))
        if bad == "incomplete":
            return stream((dict(content="partial"), None))
        if bad == "invalid":
            return tool("search_mail", '{"q":')
        if bad == "tool":
            return tool("search_mail", '{"account_id":2}')
        return tool("search_mail", '{"q":"不存在"}')

    factory.side_effect = [sdk(handler)]
    response = await client.post(URL, json={**QUESTION, "account_ids": [2] if bad == "denied" else [1]})
    events = frames(response)
    if bad == "empty":
        assert events[-1][0] == "done" and dict(events)["coverage"]["searches"][0]["total"] == 0
    else:
        assert events[-1][0] == "error"
        assert "sources" not in dict(events) and "done" not in dict(events)
        if bad == "denied":
            assert not calls
        if bad == "invalid":
            assert len(calls) == 1
    assert not client._transport.app.state.running_agents


async def test_chat_cancel_specific_run(inbox):
    client, _, factory = inbox
    started = asyncio.Event()

    class Wait(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    waiting = Wait()
    factory.side_effect = [waiting, MockModelClient(reply())]
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(URL, json=QUESTION))
        await started.wait()
        running = client._transport.app.state.running_agents
        key = next(iter(running))
        assert frames(await client.post(URL, json=QUESTION))[-1][0] == "done"
        assert list(running) == [key]
        assert (await client.post(URL + "/cancel", json={"run_id":key})).json()["stopping"]
        events = frames(await task)
        assert events[-1][1]["code"] == "cancelled" and waiting.closed and not running
        assert not (await client.post(URL + "/cancel", json={"run_id":key})).json()["stopping"]


async def test_chat_revoke_before_delta(inbox):
    client, sessions, factory = inbox

    class Revoked(MockModelClient):
        async def chat(self, messages, **kwargs):
            async with sessions.begin() as db:
                await db.execute(delete(AIGrant))
            await kwargs["on_delta"]("secret")

    factory.side_effect = [Revoked()]
    response = await client.post(URL, json=QUESTION)
    assert "secret" not in response.text and frames(response)[-1][1]["code"] == "permission"


@pytest.mark.parametrize("spec", ["2.3", "2.4"])
async def test_disconnect_cancels_without_retry(inbox, spec):
    client, _, factory = inbox
    started = asyncio.Event()
    disconnected = asyncio.Event()
    app = client._transport.app

    class Wait(MockModelClient):
        async def chat(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    waiting = Wait()
    factory.side_effect = [waiting]
    events = asyncio.Queue()
    events.put_nowait({"type": "http.request", "body": json.dumps(QUESTION).encode()})

    async def send(event):
        if event.get("body"):
            disconnected.set()

    scope = dict(type="http", method="POST", path=URL, query_string=b"", scheme="http",
                 asgi={"version":"3.0", "spec_version": spec}, http_version="1.1",
                 headers=[(b"host", b"127.0.0.1:8765"), (b"origin", b"http://127.0.0.1:8765"),
                          (b"x-mailagent", b"desktop")])
    async with asyncio.timeout(5):
        task = asyncio.create_task(app(scope, events.get, send))
        await started.wait()
        await disconnected.wait()
        events.put_nowait({"type":"http.disconnect"})
        await task
    assert not app.state.running_agents and waiting.closed and factory.call_count == 1


async def test_exhaustive_question_follows_cursor_until_last_page(inbox):
    client, _, factory = inbox
    cursors = []

    def handler(request):
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "user":
            assert "找出所有" in messages[0]["content"] and "next_cursor 为 null" in messages[0]["content"]
            return tool("search_mail", '{"q":"面试","limit":2}')
        page = json.loads(messages[-1]["content"])
        cursor = page["next_cursor"]
        if cursor is None:
            return stream((dict(content="已查看五封预览。"), "stop"))
        assert cursor not in cursors
        cursors.append(cursor)
        return tool("search_mail", json.dumps({"cursor": cursor}))

    factory.side_effect = [sdk(handler)]
    events = frames(await client.post(URL, json={**QUESTION, "question": "找出所有面试邮件，每页两封"}))
    pages = [p for e, p in events if e == "activity"]
    assert [(p["page"], p["returned"], p["shown"]) for p in pages] == [(1, 2, 2), (2, 2, 4), (3, 1, 5)]
    assert len(cursors) == 2 and dict(events)["done"]["requests"] == 4
    assert dict(events)["coverage"]["read"] == 0
    assert all(token not in str(events) for token in cursors)


async def test_interleaved_calls_and_fake_link_text(inbox):
    client, _, factory = inbox
    requests = []

    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        if len(requests) == 1:
            calls = [dict(index=i, id=f"id{i}", type="function",
                          function=dict(name="search_mail", arguments='{"q":"')) for i in (0, 1)]
            tails = [dict(index=i, function=dict(arguments=term + '"}'))
                     for i, term in [(1, "无匹配"), (0, "面试")]]
            return stream((dict(tool_calls=calls), None), (dict(tool_calls=tails), "tool_calls"))
        return stream((dict(content="不存在的邮件 M1111111111111111"), "stop"))

    factory.side_effect = [sdk(handler)]
    result = dict(frames(await client.post(URL, json=QUESTION)))
    assert result["done"]["tools"] == 2
    assert [s["total"] for s in result["coverage"]["searches"]] == [5, 0]
    assert [m["tool_call_id"] for m in requests[1]["messages"][-2:]] == ["id0", "id1"]
    assert len(requests) == 3 and not requests[-1].get("tools")
    assert "M1111111111111111" not in str(result)
    assert result["done"]["parts"][-1] == 0
    assert {s["id"] for s in result["sources"]["items"]} == {1, 3, 4, 6, 7}
