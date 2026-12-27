import pytest

from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.loop import MAX_TOOLS
from mailagent_desktop.agent.tools import ToolResult
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.llm.mock import MockModelClient
from scripts.check_interview_scale import SIZES, samples, score
from test_agent import MESSAGES, SPECS, reply


@pytest.mark.parametrize("size", SIZES)
def test_scale_fixture(size):
    cases = samples(size)
    assert len(cases) == size and sum(row[3] for row in cases) == size * 3 // 10
    for _, title, body, _ in cases:
        assert sum(q in (title + body).lower() for q in ("面试", "面谈", "interview")) == 1
    valid = " ".join(f"X{i:03}" for i, row in enumerate(cases, 1) if row[3])
    assert score(valid, cases)["recall"] == 1
    assert score("X999", cases) is None


@pytest.mark.anyio
async def test_trace_records_partial_batch_and_final_answer():
    async def lookup(call):
        return ToolResult("ok", {})

    client = MockModelClient(reply(*(["lookup"] * MAX_TOOLS), "untrusted_tool_name"), reply(text="部分结果"))
    run = ChatRun()
    agent = Agent(client, SPECS, lookup)
    agent.subscribe(run.progress)
    answer = await agent.run(MESSAGES)
    assert answer.status == "done" and answer.tool_calls == MAX_TOOLS
    assert run.rounds[0]["requested"] == ["lookup"] * MAX_TOOLS + ["未注册工具"]
    assert run.rounds[0]["executed"] == ["lookup"] * MAX_TOOLS
    assert client.requests[-1]["tools"] is None and run.rounds[-1]["answer"]
    assert "1 次申请未执行" in client.requests[-1]["messages"][-1]["content"]
    assert "untrusted_tool_name" not in str(client.requests[-1])


def test_repeat_needs_real_batch_requests_for_same_set():
    from scripts.check_interview_scale import repeated_analysis

    first = dict(kind="analysis", status="ok", group=1, candidates=200, requests=17)
    row = dict(size=200, analysis_calls=[first])
    for change in (dict(kind="page"), dict(requests=0), dict(status="invalid"), dict(group=2),
                   dict(candidates=100)):
        row["analysis_calls"].append({**first, **change})
        assert not repeated_analysis(row)
    row["analysis_calls"].append(dict(first, requests=3))
    assert repeated_analysis(row)
