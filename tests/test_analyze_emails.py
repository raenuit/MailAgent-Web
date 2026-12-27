import asyncio
import json

import pytest
from sqlalchemy import delete, update

from mailagent_desktop.agent.context import request_size
from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant import batch, settings
from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.models import AIGrant
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.tools import analyze_emails as analysis, mail_tools
from mailagent_desktop.emails.models import Email, EmailBody, EmailSyncState
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.skills import load_builtin_skills
from test_agent import reply
from test_mail_tools import NOW, completion, invoke, sessions

pytestmark = pytest.mark.anyio


class Classifier:
    def __init__(self, label="match", summary="已核实"):
        self.inputs = []
        self.label = label
        self.summary = summary

    async def chat(self, messages, **kwargs):
        assert not kwargs.get("tools") and not kwargs.get("on_delta")
        assert request_size(messages, []) <= analysis.BATCH_BYTES
        assert [m["role"] for m in messages] == ["system", "user"]
        records = json.loads(messages[1]["content"])["emails"]
        assert all(not ({"ref", "id", "email_id"} & r.keys()) for r in records)
        self.inputs.append(records)
        items = [dict(n=r["n"], label=self.label, summary=self.summary) for r in reversed(records)]
        return reply(text=json.dumps(dict(items=items)))


def new_run():
    return ChatRun(batch_slots=asyncio.Semaphore(3))


async def perform(scope, run, model, *, budget=32000, **kwargs):
    if "cursor" not in kwargs:
        data = json.loads((await invoke(scope, limit=1)).content)
        kwargs.update(search_refs=[data["search_ref"]], criteria="面试摘要")
    result = await analysis.analyze(scope, run, model, json.dumps(kwargs), budget, direct_budget=0)
    assert analysis._escaped_bytes(result.content) <= budget
    return json.loads(result.content)


@pytest.mark.parametrize("limit", [0, 20])
async def test_body_batches_one_tool_result(sessions, monkeypatch, limit):
    await add_candidates(sessions, 125, subject="校招推广", body="广告" * 600)
    classifier = Classifier("exclude")

    class Main(MockModelClient):
        async def chat(self, messages, **kwargs):
            if not kwargs.get("tools"):
                return await classifier.chat(messages, **kwargs)
            if len(self.requests) == 2:
                data = json.loads(messages[-1]["content"])
                assert len(data["items"]) == limit and data["total"] == 125
                self._responses.append(completion("analyze_emails", search_refs=[data["search_ref"]],
                                                  criteria="查找企业面试"))
            if len(self.requests) == 3:
                results = [m for m in messages if m.get("tool_call_id") == "call_analyze_emails"]
                assert len(results) == 1
                data = json.loads(results[0]["content"])
                assert data["body"]["excluded"] == 125 and data["unfinished"] == 0
                self._responses.append(reply(text="没有相关邀请"))
            return await super().chat(messages, **kwargs)

    model = Main(completion("load_skill"), completion("search_mail", q="校招", limit=limit))
    model._responses[0].choices[0].message.tool_calls[0].function.arguments = '{"name":"interview-search"}'
    monkeypatch.setattr(settings, "OpenAIClient", lambda **kwargs: model)
    run = new_run()
    answer = await ask_mail(sessions, [1], "查找企业面试", skills=load_builtin_skills(), run=run)
    assert (answer.model_requests, answer.tool_calls, run.batch_budget.used) == (4, 3, 5)
    assert len(run.token_calls) == 9 and run.coverage["read"] == 125
    assert [r["requested"] for r in run.rounds] == [["load_skill"], ["search_mail"], ["analyze_emails"], []]
    assert run.rounds[2]["batches"] == ["body"] * 5
    assert run.rounds[-1]["answer"]
    assert run.phases == ["main"] * 3 + ["body"] * 5 + ["main"]
    events = []
    while not run.queue.empty():
        events.append(run.queue.get_nowait())
    assert [data["kind"] for event, data in events if event == "activity"] == ["skill", "search"] + ["batch"] * 5
    groups = dict(events)["usage"]["groups"]
    assert groups["main"]["count"] == 4
    assert groups["body"] == dict(count=5, unknown=5, totals=None)
    assert 1 <= run.coverage["batch_peak"] <= 3
    trace, = run.coverage["analysis_calls"]
    assert trace["turn"] == 3 and trace["requests"] == 5 and trace["route"] == "batch"
    assert trace["arguments"]["criteria"] == "查找企业面试" and "mode" not in trace["arguments"]
    assert "analysis_calls" not in str(model.requests)
    assert run.coverage["listed"] == limit
    assert [len(r) for r in classifier.inputs] == [25] * 5


async def test_batch_exclusions_never_allocate_new_citations(sessions):
    async with mail_tools(sessions, [1, 2]) as scope:
        result = await perform(scope, new_run(), Classifier("exclude"))
        assert not result["items"] and len(scope.read) == 11
        # perform 搜索时只展示了第一封。已经显示的编号不因排除而失效。
        assert scope.citation_source(1).email_id == 1
        with pytest.raises(ToolError):
            scope.citation_source(2)


async def test_body_only_contract(sessions):
    assert set(analysis.SPEC["function"]["parameters"]["properties"]) == {"search_refs", "criteria", "cursor"}
    async with mail_tools(sessions, [1, 2]) as scope:
        model = Classifier()
        data = await perform(scope, new_run(), model)
        assert "mode" not in data and "preview" not in data
        assert len(model.inputs) == 1 and len(scope.read) == 11
        assert all("body" in r and "snippet" not in r for r in model.inputs[0])
        assert len(model.inputs[0][0]["body"]) > 5000
        with pytest.raises(ToolError):
            await perform(scope, new_run(), model, **{"mode": "preview"})


async def test_full_size_and_failures(sessions, monkeypatch):
    monkeypatch.setattr(analysis, "BATCH_BYTES", 5000)
    async with sessions.begin() as db:
        await db.execute(update(EmailBody).where(EmailBody.email_id.in_([5, 6])).values(body_text="字"*950))
    async with mail_tools(sessions, [1, 2]) as scope:
        model = Classifier()
        data = await perform(scope, new_run(), model, budget=8192)
        assert data["body"]["errors"] == dict(oversized=1, empty=1, missing=1, parse_error=1)
        assert data["unfinished"] == 4 and data["body"]["success"] == 10
        assert len(model.inputs) >= 2 and all("body" in r for b in model.inputs for r in b)


@pytest.mark.parametrize("numbers", [[1], [1, 1], [1, 3]])
async def test_bad_numbers(numbers):
    response = reply(text=json.dumps({"items": [dict(n=i, label="match", summary="ok") for i in numbers]}))
    with pytest.raises(ValueError):
        analysis.parse(response, 2)


async def test_budget_and_invalid_response(sessions, monkeypatch):
    monkeypatch.setattr(batch, "MAX_BATCH_REQUESTS", 1)
    async with mail_tools(sessions, [1, 2]) as scope:
        run = new_run()
        data = await perform(scope, run, Classifier())
        assert data["body"]["success"] == len(scope.read) == 11
        again = await perform(scope, run, Classifier())
        assert again["requests"] == 0 and again["body"]["unstarted"] == 14
        for invalid in (reply(text="{}"), ModelError("timeout")):
            data = await perform(scope, new_run(), MockModelClient(invalid))
            assert data["body"]["failed"] == data["unfinished"] == 14
            assert data["body"]["errors"].get("invalid_response", data["body"]["errors"].get("timeout")) == 11


async def test_continuation_and_stale_data(sessions):
    async with mail_tools(sessions, [1, 2]) as scope:
        run, model = new_run(), Classifier(summary="长"*220)
        first = await perform(scope, run, model, budget=4096)
        assert first["remaining"] > 0
        cursor = first["next_cursor"]
        first_refs = [item["ref"] for item in first["items"]]
        hidden = scope.read.difference(first_refs)
        assert len(hidden) == first["remaining"]
        for ref in hidden:
            with pytest.raises(ToolError):
                scope.citation_number(ref)
        more = await perform(scope, run, model, cursor=cursor)
        assert more["remaining"] == 0 and len(more["items"]) == first["remaining"]
        refs = first_refs + [item["ref"] for item in more["items"]]
        assert [scope.citation_source(i).ref for i in range(1, len(refs) + 1)] == refs
        assert len(run.analyses) == len(model.inputs) == 1
        first_trace, next_trace = run.analysis_calls
        assert first_trace["next_cursor"] == next_trace["arguments"]["cursor"] == cursor
        assert next_trace["kind"] == "page" and next_trace["requests"] == 0
        assert first_trace["group"] == next_trace["group"]
        async with sessions.begin() as db:
            await db.execute(update(EmailSyncState).values(uid_validity=8))
        with pytest.raises(PermissionError):
            await perform(scope, run, model, cursor=cursor)


@pytest.mark.parametrize("revoke", [True, False])
async def test_cancel_inflight(sessions, revoke):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    class Block:
        async def chat(self, *args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

    async with mail_tools(sessions, [1]) as scope:
        run = new_run()
        task = asyncio.create_task(perform(scope, run, Block()))
        await asyncio.wait_for(entered.wait(), 5)
        if revoke:
            async with sessions.begin() as db:
                await db.execute(delete(AIGrant))
        else:
            task.cancel()
        with pytest.raises(PermissionError if revoke else asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert cleaned.is_set() and not scope.read and not run.analyses


async def test_keyword_body_and_empty_search(sessions):
    async with sessions.begin() as db:
        await db.execute(update(EmailBody).where(EmailBody.email_id == 1).values(body_text="开头"*500 + "面谈安排"))
    async with mail_tools(sessions, [1]) as scope:
        run, model = new_run(), Classifier("exclude")
        for keyword in ["查无此信", "面谈"]:
            data = json.loads((await invoke(scope, q=keyword)).content)
            args = json.dumps(dict(search_refs=[data["search_ref"]], criteria="面谈"))
            result = await analysis.analyze(scope, run, model, args, 32768, direct_budget=0)
            assert json.loads(result.content)["candidates"] == data["total"]
        assert len(model.inputs) == 1 and "面谈安排" in model.inputs[0][0]["body"]


async def test_mixed_batches_preserve_successes(sessions):
    class Partial(Classifier):
        async def chat(self, messages, **kwargs):
            if len(json.loads(messages[1]["content"])["emails"]) == 9:
                raise ModelError("network")
            return await super().chat(messages, **kwargs)

    await add_candidates(sessions, 48)
    async with mail_tools(sessions, [1, 2]) as scope:
        result = await perform(scope, new_run(), Partial("exclude"))
        stage = result["body"]
        assert stage["success"] == stage["excluded"] == 50
        assert stage["errors"]["network"] == 9 and result["unfinished"] == 12
        assert stage["planned"] == stage["success"] + stage["failed"] + stage["unstarted"]


async def test_full_direct_exact_wire_budget_and_fallback(sessions):
    async with sessions.begin() as db:
        await db.execute(update(EmailBody).where(EmailBody.email_id == 1).values(body_text='汉"\n'*9000))
    async with mail_tools(sessions, [1, 2]) as scope:
        ref = json.loads((await invoke(scope, limit=0)).content)["search_ref"]
        args = json.dumps(dict(search_refs=[ref], criteria="时间地点"))
        run, model = new_run(), Classifier()
        result = await analysis.analyze(scope, run, model, args, 200000)
        size = analysis._escaped_bytes(result.content)
        assert size > analysis.RESULT_BYTES
        data = json.loads(result.content)
        assert data["route"] == "direct" and len(data["items"]) == 14
        assert len(data["items"][0]["body"]) == 27000
        assert [scope.citation_number(item["ref"]) for item in data["items"]] == list(range(1, 15))
        assert data["unfinished"] == 3 and len(scope.read) == 11
        assert data["body"]["errors"] == dict(empty=1, missing=1, parse_error=1)
        assert not model.inputs and not run.batch_budget.used
        assert (await analysis.analyze(scope, run, model, args, size)).content == result.content
        smaller = await analysis.analyze(scope, run, model, args, size, direct_budget=size-1)
        assert json.loads(smaller.content)["route"] == "batch" and model.inputs


async def add_candidates(sessions, count, subject="并发", body="请参加面试"):
    async with sessions.begin() as db:
        ids = range(100, 100 + count)
        db.add_all(Email(id=i, uid=i, email_account_id=1, uid_validity=7, subject=f"{subject}{i}",
                         received_at=NOW) for i in ids)
        await db.flush()
        db.add_all(EmailBody(email_id=i, body_text=body) for i in ids)


async def test_rolling_window_order_usage_and_two_shared_runs(sessions):
    await add_candidates(sessions, 100)
    shared = asyncio.Semaphore(3)
    peak = active = 0
    fourth = asyncio.Event()
    arrived = asyncio.Event()
    release = asyncio.Event()

    class Racing(Classifier):
        async def chat(self, messages, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                records = json.loads(messages[1]["content"])["emails"]
                first = records[0]["subject"]
                if active == 3:
                    arrived.set()
                if first == "并发199":
                    await fourth.wait()
                elif first == "并发124":
                    fourth.set()
                else:
                    await release.wait()
                response = await super().chat(messages, **kwargs)
                return response
            finally:
                active -= 1

    async def query():
        run = ChatRun(batch_slots=shared)
        async with mail_tools(sessions, [1]) as scope:
            data = json.loads((await invoke(scope, q="并发")).content)
            args = analysis.Args(search_refs=[data["search_ref"]], criteria="邀请")
            candidates = await scope.collect_candidates(args.search_refs)
            stage, items = await analysis.classify(scope, run, Racing(), candidates, args.criteria)
            assert [s for s, _ in items] == list(candidates)
            assert stage.success == stage.sent == 100
            assert len(run.token_calls) == run.batch_budget.used == 4
            events = []
            while not run.queue.empty():
                events.append(run.queue.get_nowait())
            assert sorted(d["batch"] for e, d in events if e == "activity") == list(range(1, 5))
            return run

    first = asyncio.create_task(query())
    await asyncio.wait_for(arrived.wait(), 5)
    second = asyncio.create_task(query())
    await asyncio.sleep(.05)
    release.set()
    r1, r2 = await asyncio.wait_for(asyncio.gather(first, second), 8)
    assert r1.batch_budget.peak == peak == 3
    assert r2.batch_budget.active == active == 0


@pytest.mark.parametrize("stop", ["cancel", "revoke", "limit"])
async def test_stop_parallel_batches(sessions, stop):
    await add_candidates(sessions, 125)
    three = asyncio.Event()
    started = cleaned = 0

    class Slow:
        async def chat(self, messages, **kwargs):
            nonlocal started, cleaned
            started += 1
            try:
                if started == 3:
                    three.set()
                if stop == "limit":
                    await three.wait()
                    raise ModelError("rate_limit")
                await asyncio.Event().wait()
            finally:
                cleaned += 1

    run = new_run()
    async with mail_tools(sessions, [1]) as scope:
        work = asyncio.create_task(perform(scope, run, Slow()))
        await asyncio.wait_for(three.wait(), 5)
        if stop == "limit":
            result = await asyncio.wait_for(work, 5)
            assert result["body"]["failed"] == 75
            assert result["body"]["unstarted"] == 57
        else:
            if stop == "cancel":
                work.cancel()
            else:
                async with sessions.begin() as db:
                    await db.execute(delete(AIGrant))
            with pytest.raises(asyncio.CancelledError if stop == "cancel" else PermissionError):
                await asyncio.wait_for(work, 5)
        assert started == cleaned == run.batch_budget.used == 3
        assert run.batch_budget.active == 0 and not scope.read


async def test_window_respects_remaining_budget(sessions, monkeypatch):
    await add_candidates(sessions, 100)
    monkeypatch.setattr(batch, "MAX_BATCH_REQUESTS", 2)
    async with mail_tools(sessions, [1]) as scope:
        run = new_run()
        result = await perform(scope, run, Classifier("exclude"))
        assert result["requests"] == 2 and result["body"]["success"] == 50
        assert result["unfinished"] == 57
        assert not run.batch_budget.remaining


async def test_analysis_trace_groups_and_errors(sessions):
    async with mail_tools(sessions, [1, 2]) as scope:
        run = new_run()
        for query, criteria in [("", "第一问"), ("通知", "只查企业"), ("通知1", "按日期")]:
            ref = json.loads((await invoke(scope, q=query)).content)["search_ref"]
            args = dict(search_refs=[ref], criteria=criteria)
            await analysis.analyze(scope, run, Classifier(), json.dumps(args), 100000)
            assert run.analysis_calls[-1]["arguments"] == args
        assert [entry["group"] for entry in run.analysis_calls] == [1, 1, 2]
        assert all(entry["route"] == "direct" and entry["requests"] == 0 for entry in run.analysis_calls)
        with pytest.raises(ToolError):
            await analysis.analyze(scope, run, Classifier(), '{"criteria":"abc","extra":"secret"}', 20000)
        assert run.analysis_calls[-1]["status"] == "invalid" and "secret" not in str(run.analysis_calls)
        with pytest.raises(ToolError):
            await analysis.analyze(scope, run, Classifier(), '{"cursor":"A0000000000000000"}', 20000)
        assert run.analysis_calls[-1]["status"] == "rejected"
        assert not run.analysis_calls[-1]["requests"]


@pytest.mark.parametrize("count, sizes", [
    (49, []), (50, []), (51, [25, 25, 1]), (200, [25] * 8),
])
async def test_count_routing_after_dedup(sessions, monkeypatch, count, sizes):
    await add_candidates(sessions, count)

    async def no_direct(*args):
        pytest.fail("超过 50 封不应先试装全部正文")

    if sizes:
        monkeypatch.setattr(analysis, "direct_bodies", no_direct)
    async with mail_tools(sessions, [1]) as scope:
        data = json.loads((await invoke(scope, q="并发", limit=0)).content)
        args = json.dumps(dict(search_refs=[data["search_ref"]] * 2, criteria="核实"))
        model = Classifier("exclude")
        result = await analysis.analyze(scope, new_run(), model, args, 256 * 1024)
        payload = json.loads(result.content)
        assert payload["route"] == ("batch" if sizes else "direct")
        assert payload["candidates"] == len(scope.read) == count
        assert payload["unfinished"] == 0
        assert sorted(map(len, model.inputs)) == sorted(sizes)
