import json

import pytest

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.skills import SkillRegistry, load_builtin_skills, parse_skill
from test_chat import URL, QUESTION, frames, sdk, stream, tool
from test_conversation import ask, create
from test_memory_retrieval import enable
from test_summary import inbox, reply

NAME = "interview-search"
ARGS = json.dumps({"name": NAME})


def names(request):
    return {t["function"]["name"] for t in request["tools"]}


@pytest.mark.anyio
async def test_skill_is_lazy_and_injected_once(inbox):
    client, _, factory = inbox
    requests = []
    skill = load_builtin_skills().get(NAME)

    def handle(request):
        data = json.loads(request.content)
        requests.append(data)
        if len(requests) <= 2:
            return tool("load_skill", ARGS)
        if len(requests) == 3:
            return tool("search_mail", '{"q":"面试"}')
        return stream((dict(content="完成"), "stop"))

    factory.side_effect = [sdk(handle)]
    events = frames(await client.post(URL, json=QUESTION))
    assert dict(events)["done"] == dict(text="完成", requests=4, tools=3)
    first = requests[0]
    assert all(r["tools"] == first["tools"] for r in requests)
    assert names(first) == {"load_skill", "search_mail", "read_mail", "analyze_emails", "read_draft", "save_draft", "calculate"}
    system = first["messages"][0]["content"]
    assert NAME in system and skill.metadata.description in system
    assert "allowed_tools" not in system and skill.body not in system
    assert all(r["messages"][0]["content"] == system for r in requests)
    loaded = requests[1]["messages"][-1]
    assert loaded["role"] == "tool" and loaded["tool_call_id"] == "load_skill"
    assert loaded["content"].endswith(skill.body)
    assert "已加载" in requests[2]["messages"][-1]["content"]
    assert sum(skill.body in (m.get("content") or "") for m in requests[-1]["messages"]) == 1
    assert "load_skill" in [d["step"] for e, d in events if e == "progress"]
    assert skill.body not in str(events)


@pytest.mark.anyio
async def test_new_question_new_skill_and_no_summary_leak(inbox):
    client, _, factory = inbox
    await enable(client)
    key = await create(client)
    calls = []

    def handle(request):
        data = json.loads(request.content)
        calls.append(data)
        if data["messages"][-1]["role"] == "user":
            return tool("load_skill", ARGS)
        return stream((dict(content="完成"), "stop"))

    summary = MockModelClient(reply())
    factory.side_effect = [sdk(handle), sdk(handle), summary]
    first = dict(frames(await client.post(URL, json=ask(key, "查面试邀请"))))["done"]
    second = ask(key, "再查面试邀请", first["turn_id"], 2)
    assert "done" in dict(frames(await client.post(URL, json=second)))
    body = load_builtin_skills().get(NAME).body
    assert len(calls) == 4
    # 首轮初始请求不含技能正文；统一会话流保留 load_skill 豁免批次到下一轮，且摘要请求不泄露。
    assert "load_skill" in names(calls[0]) and "propose_memory" not in names(calls[0])
    assert all(body not in (m.get("content") or "") for m in calls[0]["messages"])
    assert calls[1]["messages"][-1]["content"].endswith(body)
    assert "load_skill" in names(calls[2]) and "propose_memory" not in names(calls[2])
    assert any(m.get("role") == "tool" and body in (m.get("content") or "") for m in calls[2]["messages"])
    assert calls[3]["messages"][-1]["content"].endswith(body)
    assert (await client.post("/api/assistant/summary", json={"email_id": 1})).status_code == 200
    assert NAME not in str(summary.requests) and "load_skill" not in str(summary.requests)


@pytest.mark.anyio
async def test_empty_registry_and_direct_search(inbox):
    _, sessions, factory = inbox
    plain, ordinary = MockModelClient(reply()), MockModelClient(reply())
    factory.side_effect = [plain, ordinary]
    await ask_mail(sessions, [1], "普通问题", skills=SkillRegistry())
    await ask_mail(sessions, [1], "普通问题", skills=load_builtin_skills())
    assert "load_skill" not in names(plain.requests[0]) and NAME not in str(plain.requests)
    assert len(ordinary.requests) == 1 and "load_skill" in names(ordinary.requests[0])
    assert load_builtin_skills().get(NAME).body not in ordinary.requests[0]["messages"][0]["content"]


@pytest.mark.parametrize("bad", ["{}", "{", '{"name":123}', '{"name":"../secret"}',
                                  '{"name":"interview-search","path":"secret"}'])
def test_bad_args_do_not_activate(bad):
    session = SkillSession(load_builtin_skills())
    with pytest.raises(ToolError, match="不跨提问生效"):
        session.check_tool("analyze_emails")
    with pytest.raises(ToolError) as exc:
        session.load(bad)
    assert session.active is None and "secret" not in str(exc.value)
    assert session.load(ARGS).content.endswith(session.active.body)


def test_multiple_skills_and_business_tools_only():
    other = parse_skill(b"---\nname: other\ndescription: demo\nallowed_tools: [search_mail]\n---\nDemo")
    session = SkillSession(SkillRegistry([other, load_builtin_skills().get(NAME)]))
    session.load('{"name":"other"}')
    session.load(ARGS)
    assert session.loaded["other"] == other
    session.check_tool("read_mail")
    session.check_tool("search_mail")
    with pytest.raises(ToolError, match="不允许"):
        session.check_tool("unknown")


@pytest.mark.anyio
async def test_skill_does_not_disable_base_search(inbox):
    _, sessions, factory = inbox
    restricted = parse_skill(b"---\nname: inspect\ndescription: demo\nallowed_tools: [read_mail]\n---\nDemo")
    skills = SkillRegistry([restricted])
    requests = []

    def handle(request):
        data = json.loads(request.content)
        requests.append(data)
        if len(requests) == 1:
            return tool("load_skill", '{"name":"inspect"}')
        if len(requests) in (2, 4):
            return tool("search_mail", '{"q":"面试"}')
        return stream((dict(content="完成"), "stop"))

    factory.side_effect = [sdk(handle), sdk(handle)]
    await ask_mail(sessions, [1], "测试技能限制", run=ChatRun(), skills=skills)
    await ask_mail(sessions, [1], "查找面试", run=ChatRun(), skills=skills)
    assert len(requests) == 5 and "search_mail" in names(requests[0])
    assert all(r["tools"] == requests[0]["tools"] for r in requests)
    assert json.loads(requests[2]["messages"][-1]["content"])["total"] > 0
    assert json.loads(requests[4]["messages"][-1]["content"])["total"] > 0
