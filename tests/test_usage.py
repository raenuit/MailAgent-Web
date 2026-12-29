from types import SimpleNamespace

import pytest

from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.llm.usage import Tokens, read_usage, report

pytestmark = pytest.mark.anyio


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


async def test_stage_usage_does_not_double_count_or_hide_unknown():
    run = ChatRun()
    known = Tokens(input=20, output=3, hit=8, miss=12)
    run.record_usage(known, compression=True)
    run.progress(SimpleNamespace(kind="turn_start", turn=1))
    run.progress(SimpleNamespace(kind="turn_end", usage=known, requested=("call_mcp_tool",)))
    while not run.queue.empty():
        _, data = run.queue.get_nowait()
    assert data["phases"] == ["compression", "main"]
    assert data["totals"] == dict(input=40, hit=16, miss=24, output=6)
    assert data["groups"]["main"] == dict(count=1, unknown=0, totals=known.model_dump())
    assert data["groups"]["compression"] == dict(count=1, unknown=0, totals=known.model_dump())
