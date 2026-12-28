import asyncio
import json

import pytest

from mailagent_desktop.assistant.citations import CitationParser, MAX_DIGITS
from mailagent_desktop.assistant.tools import mail_tools
from mailagent_desktop.assistant.tools import analyze_emails as analysis
from test_analyze_emails import Classifier, new_run
from mailagent_desktop.llm.mock import MockModelClient
from test_chat import QUESTION, URL, frames, sdk, stream, tool
from test_conversation import ask, create
from test_mail_tools import sessions, invoke
from test_summary import inbox


def parsed(chunks):
    parser = CitationParser()
    parts = []
    for chunk in chunks:
        parts.extend(parser.feed(chunk))
        assert len(parser.pending) <= MAX_DIGITS + 3
    parts.extend(parser.finish())
    assert not parser.finish()
    return "".join(str(p) if isinstance(p, str) else f"<{p}>" for p in parts)


@pytest.mark.parametrize("raw, expected", [
    ("中文😀[重要]开会[[12]][[1]]。", "中文😀[重要]开会<12><1>。"),
    ("普通[内容]和[[标题]]及尾部[", "普通[内容]和[[标题]]及尾部["),
    ("[[0]][[01]][[1234567]][[2]]", "<0><0><0><2>"),
    ("时间[[12]", "时间<0>"), ("[[[1]]", "[<1>"), ("[[", "<0>"),
    ("引用M0123456789abcdef、Dabcdef0123456789、A0011223344556677", "引用<0>、<0>、<0>"),
])
def test_every_boundary(raw, expected):
    for split in range(len(raw) + 1):
        assert parsed([raw[:split], raw[split:]]) == expected
    assert parsed(raw) == expected


@pytest.mark.anyio
async def test_cancel_partial_marker(inbox):
    client, _, factory = inbox
    started = asyncio.Event()

    class Pending(MockModelClient):
        async def chat(self, *args, on_delta, **kwargs):
            await on_delta("已找到[[12")
            started.set()
            await asyncio.Event().wait()

    factory.side_effect = [Pending()]
    async with asyncio.timeout(5):
        request = asyncio.create_task(client.post(URL, json=QUESTION))
        await started.wait()
        runs = client._transport.app.state.running_agents
        await client.post(URL + "/cancel", json={"run_id": next(iter(runs))})
        events = frames(await request)
    assert events[-1][1]["code"] == "cancelled"
    assert "".join(d["text"] for e, d in events if e == "delta") == "已找到"
    assert not runs and not {"citation", "done"}.intersection(dict(events))


def test_long_invalid_marker_is_bounded():
    assert parsed("[[" + "1" * 9000 + "]]正常") == "<0>正常"


@pytest.mark.anyio
async def test_inline_conversation(inbox):
    client, _, factory = inbox
    key = await create(client)
    refs = []

    def handler(request):
        data = json.loads(request.content)
        if not data.get("tools"):
            return stream((dict(content="篡改的回答[[1]]"), "stop"))
        assert "内嵌原信" in data["messages"][0]["content"]
        assert "select_sources" not in {t["function"]["name"] for t in data["tools"]}
        last = data["messages"][-1]
        if last["role"] == "user":
            return tool("search_mail", '{"q":"面试"}')
        items = json.loads(last["content"])["items"]
        assert [i["cite"] for i in items] == list(range(1, len(items)+1))
        refs.extend(i["ref"] for i in items)
        return stream((dict(content="一[通知]["), None), (dict(content="[2]"), None),
                      (dict(content="][[1]]二[[2]][[999]]"), "stop"))

    factory.side_effect = [sdk(handler)]
    data = ask(key, "列出面试邮件")
    events = frames(await client.post(URL, json=data))
    done = dict(events)["done"]
    assert done["text"] == "一[通知]二"
    assert done["parts"] == ["一[通知]", 1, 2, "二", 1, 0]
    assert len(done["cards"]) == 2
    assert [c["id"] for c in done["cards"]] == [6, 7]
    assert len([1 for e, _ in events if e == "citation"]) == 4
    assert "".join(d["text"] for e, d in events if e == "delta") == done["text"]
    assert "[[" not in str(done["text"]) and refs[0] not in str(done)
    replay = dict(frames(await client.post(URL, json=data)))["done"]
    assert replay["requests"] == 0 and replay["parts"] == done["parts"]
    assert replay["text"] == done["text"] and len(replay["cards"]) == 2
    page = (await client.get(f"/api/assistant/conversations/{key}")).json()
    latest = page["turns"][-1]
    assert latest["parts"] == done["parts"]
    assert latest["history_bytes"] == done["history_bytes"] == replay["history_bytes"]

    def followup(request):
        messages = json.loads(request.content)["messages"]
        assert messages[2].get("tool_calls") and messages[3]["role"] == "tool"
        items = json.loads(messages[3]["content"])["items"]
        assert [i["ref"] for i in items] == refs
        assert [i["cite"] for i in items] == list(range(1, len(items) + 1))
        assert messages[4]["role"] == "assistant"
        assert messages[5]["content"].endswith("毕业通知呢")
        return stream((dict(content="请指定原信"), "stop"))

    factory.side_effect = [sdk(lambda _: stream((dict(content="其他主题"), "stop"))), sdk(followup)]
    second = ask(key, "毕业通知呢", done["turn_id"], 2)
    two = dict(frames(await client.post(URL, json=second)))["done"]
    third = ask(key, "之前面试的第一项", two["turn_id"], 3)
    assert dict(frames(await client.post(URL, json=third)))["done"]["text"] == "请指定原信"


@pytest.mark.anyio
async def test_inline_direct_and_fallback(sessions):
    async with mail_tools(sessions, [1, 2]) as scope:
        data = json.loads((await invoke(scope, limit=0)).content)
        args = json.dumps(dict(search_refs=[data["search_ref"]], criteria="核实"))
        run = new_run()
        trial = await analysis.analyze(scope, run, Classifier(summary="长"*220), args, 4096)
        page = json.loads(trial.content)
        assert page["next_cursor"] and page["route"] == "batch"
        assert analysis._escaped_bytes(trial.content) <= 4096
        for item in page["items"]:
            assert scope.citation_source(item["cite"]).ref == item["ref"]
        assert page["items"][1]["cite"] == 2
        more = await analysis.analyze(scope, run, Classifier(), json.dumps({"cursor": page["next_cursor"]}), 32000)
        for item in json.loads(more.content)["items"]:
            assert scope.citation_number(item["ref"]) == item["cite"]
        full = json.loads((await analysis.analyze(scope, run, Classifier(), args, 100000)).content)
        assert full["route"] == "direct"
        for item in full["items"]:
            assert scope.citation_number(item["ref"]) == item["cite"]
        read = json.loads((await invoke(scope, "read_mail", ref=full["items"][0]["ref"])).content)
        assert read["cite"] == full["items"][0]["cite"]


def test_grouped_followup_across_topics():
    from mailagent_desktop.llm.practice import _target
    from mailagent_desktop.assistant.history import history_pair
    from mailagent_desktop.assistant.citations import restore_parts

    messages = [{"role": "system", "content": ""}]
    messages += history_pair("面试", "改期和邀请", ["A", "B", "C"], ["改期", 1, 2, "和邀请", 3])
    messages += history_pair("快递", "物流", ["D", "E"])
    assert _target(messages, "之前面试的第二项") == "C"
    assert _target(messages, "之前面试的第一项") == ""
    assert _target(messages, "第二封快递") == "E"
    for raw in ("[", "[[1,1],[0,2]]", "[[1,3]]", "[[false,1]]", "[[5,1]]"):
        assert restore_parts("旧记录", raw, 2) is None


@pytest.mark.anyio
@pytest.mark.parametrize("result", ["correct", "invalid", "changed", "swapped", "budget", "network"])
async def test_one_revision_or_safe_fallback(inbox, monkeypatch, result):
    import httpx
    from mailagent_desktop.agent import loop
    client, _, factory = inbox
    key = await create(client)
    if result == "budget":
        monkeypatch.setattr(loop, "MAX_TURNS", 2)
    calls = []
    draft = "1. 原信[[1]][[1]]\n2. 另一封"

    def handler(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1:
            return tool("search_mail", '{"q":"面试"}')
        if len(calls) == 2:
            if result == "budget":
                assert not data.get("tools")
                return httpx.Response(200, json=dict(id="end", object="chat.completion", created=1, model="mock",
                    choices=[dict(index=0, finish_reason="stop", message=dict(role="assistant", content=draft))]))
            return stream((dict(content=draft), "stop"))
        assert len(calls) == 3 and not data.get("tools") and not data.get("stream")
        assert data["messages"][-1]["content"].startswith("【引用修正】")
        if result == "network":
            raise httpx.ConnectError("offline")
        candidate = "1. 原信[[1]]\n2. 另一封[[2]]"
        if result == "swapped":
            candidate = "1. 原信[[2]]\n2. 另一封[[1]]"
        if result == "invalid":
            candidate = candidate.replace("[[2]]", "[[999]]")
        if result == "changed":
            candidate = candidate.replace("另一封", "改写后的正文")
        return httpx.Response(200, json=dict(id="fix", object="chat.completion", created=1, model="mock",
            choices=[dict(index=0, finish_reason="stop", message=dict(role="assistant", content=candidate))]))

    factory.side_effect = [sdk(handler)]
    events = frames(await client.post(URL, json=ask(key, "列出面试")))
    done = dict(events)["done"]
    assert done["requests"] == len(calls) == (2 if result == "budget" else 3)
    assert done["parts"] == ["1. 原信", 1, "\n2. 另一封", 2 if result == "correct" else 0]
    assert done["text"] == "1. 原信\n2. 另一封"
    assert sum(e == "done" for e, _ in events) == 1
    page = (await client.get(f"/api/assistant/conversations/{key}")).json()
    assert len(page["turns"]) == 1 and page["turns"][0]["parts"] == done["parts"]


def test_history_ref_mask_and_multiline():
    from types import SimpleNamespace
    from mailagent_desktop.assistant.citations import _mark_missing
    assert parsed(list("原信M123456789abcdef0。")) == "原信<0>。"
    text = "1. 公司\n   - 时间\n   - 地点[[1]]\n2. 另一项\n\n说明：\n- 检索有限"
    scope = SimpleNamespace(listed={"a"})
    assert _mark_missing(text, scope) == text.replace("另一项", "另一项[[0]]")
    assert _mark_missing("共 12 封", scope) == "共 12 封"
    assert _mark_missing("X11[[1]] X22 X33 [[3]]", scope) == "X11[[1]] X22[[0]] X33 [[3]]"


@pytest.mark.anyio
async def test_disappeared_source_does_not_shift_remaining_labels(inbox, monkeypatch):
    from sqlalchemy import delete
    from mailagent_desktop.assistant.chat import ChatRun
    from mailagent_desktop.emails.models import Email
    client, _, factory = inbox
    key = await create(client)
    collect = ChatRun.collect

    async def remove_before_collection(run, sessions, scope):
        async with sessions.begin() as db:
            await db.execute(delete(Email).where(Email.id == scope.sources[scope.selected[0]].email_id))
        await collect(run, sessions, scope)

    def handler(request):
        if json.loads(request.content)["messages"][-1]["role"] == "user":
            return tool("search_mail", '{"q":"面试"}')
        return stream((dict(content="甲[[1]]乙[[2]]甲[[1]]"), "stop"))

    monkeypatch.setattr(ChatRun, "collect", remove_before_collection)
    factory.side_effect = [sdk(handler)]
    done = dict(frames(await client.post(URL, json=ask(key, "列出面试"))))["done"]
    assert done["parts"] == ["甲", 0, "乙", 1, "甲", 0]
    assert [card["id"] for card in done["cards"]] == [6]
    page = (await client.get(f"/api/assistant/conversations/{key}")).json()
    assert page["turns"][0]["parts"] == done["parts"]
