import json
from types import SimpleNamespace

import httpx
import pytest

from mailagent_desktop.llm.usage import read_usage, report
from test_chat import frames, QUESTION, stream, tool, URL
from test_llm import client_for, completion
from test_summary import inbox

pytestmark = pytest.mark.anyio


def with_usage(response, usage, *, separate):
    chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    chunks[-1]["usage"] = usage
    if separate:
        chunks.append(dict(chunks[-1], choices=[]))
    body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          text=body + "data: [DONE]\n\n")


async def test_usage_stream_multi_call_and_no_double_count(inbox):
    client, _, factory = inbox
    calls = []

    def handler(request):
        data = json.loads(request.content)
        assert data["stream_options"] == {"include_usage": True}
        calls.append(data)
        if len(calls) == 1:
            usage = dict(prompt_tokens=100, completion_tokens=12, total_tokens=112,
                         prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=100)
            return with_usage(tool("search_mail", '{"q":"面试"}'), usage, separate=True)
        usage = dict(prompt_tokens=300, completion_tokens=18, total_tokens=318,
                     prompt_tokens_details={"cached_tokens": 200})
        return with_usage(stream((dict(content="OK"), "stop")), usage, separate=False)

    factory.side_effect = [client_for(handler)]
    events = frames(await client.post(URL, json=QUESTION))
    assert events[-1][0] == "done"
    first, second = [p for e, p in events if e == "usage"]
    assert first["totals"] == dict(input=100, output=12, hit=0, miss=100)
    assert second["totals"] == dict(input=400, output=30, hit=200, miss=200)
    assert len(second["calls"]) == 2 and second["calls"][1]["hit"] == 200


async def test_unknown_or_inconsistent_cache_is_not_zero():
    assert read_usage(None) is None and report([None]).totals is None
    for fields in ({}, {"prompt_cache_hit_tokens": 6},
                   {"prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 2}):
        unknown = read_usage(SimpleNamespace(prompt_tokens=5, completion_tokens=1, **fields))
        assert unknown.hit is None and unknown.miss is None
    good = read_usage(SimpleNamespace(prompt_tokens=5, completion_tokens=0, prompt_cache_miss_tokens=0))
    assert report([None, good]).totals == good
    assert good.hit == 5
    assert report([good, unknown]).totals.hit is None


async def test_summary_usage(inbox):
    client, _, factory = inbox
    data = completion()
    data["usage"].update(prompt_cache_hit_tokens=10, prompt_cache_miss_tokens=5)
    factory.side_effect = [client_for(lambda req: httpx.Response(200, json=data))]
    response = await client.post("/api/assistant/summary", json={"email_id": 1})
    assert response.json()["usage"]["totals"] == dict(input=15, output=3, hit=10, miss=5)


async def test_stage_usage_does_not_double_count_or_hide_unknown():
    from mailagent_desktop.assistant.chat import ChatRun
    from mailagent_desktop.llm.usage import Tokens
    run = ChatRun()
    known = Tokens(input=20, output=3, hit=8, miss=12)
    run.record_usage(known, compression=True)
    run.progress(SimpleNamespace(kind="turn_start", turn=1))
    run.record_usage(None, phase="body")
    run.record_usage(known, phase="body")
    run.progress(SimpleNamespace(kind="turn_end", usage=known, requested=("analyze_emails",)))
    while not run.queue.empty():
        _, data = run.queue.get_nowait()
    assert data["phases"] == ["compression", "main", "body", "body"]
    assert data["totals"] == dict(input=60, hit=24, miss=36, output=9)
    assert data["groups"]["body"] == dict(count=2, unknown=1, totals=known.model_dump())


async def test_concurrent_usage_in_request_order():
    from mailagent_desktop.assistant.chat import ChatRun
    from mailagent_desktop.llm.usage import Tokens

    run = ChatRun()
    run.progress(SimpleNamespace(kind="turn_start", turn=1))
    slots = [run.start_batch("body") for _ in range(3)]
    for i in (2, 0, 1):
        run.finish_batch(slots[i], Tokens(input=i+1, output=2, hit=0, miss=i+1))
    run.progress(SimpleNamespace(kind="turn_end", requested=("analyze_emails",), usage=None))
    assert run.phases == ["main", "body", "body", "body"]
    assert [t.input for t in run.token_calls[1:]] == [1, 2, 3]
    while not run.queue.empty():
        _, data = run.queue.get_nowait()
    assert data["groups"]["body"]["totals"]["input"] == 6
    assert data["groups"]["body"]["count"] == 3
