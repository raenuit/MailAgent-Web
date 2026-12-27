from datetime import datetime, timedelta

import pytest

from mailagent_desktop.agent import context
from mailagent_desktop.assistant.history import SavedTurn
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.memory.repository import memory_message
from mailagent_desktop.memory.retrieval import Snapshot
from mailagent_desktop.memory.schemas import MemoryRecord
from test_chat import URL, frames
from test_conversation import ask, create
from test_memory_retrieval import MEM, PREF, enable
from test_summary import inbox, reply


def notices(messages):
    return [m for m in messages if m.get("name") == "memory_correction"]


@pytest.mark.anyio
async def test_updates_rebuilt_for_each_chat(inbox):
    client, _, factory = inbox
    await enable(client)
    a, b = await create(client), await create(client)
    models = [MockModelClient(reply()) for _ in range(8)]
    factory.side_effect = models
    previous = {}

    async def send(key, index, ignore=False):
        data = ask(key, f"问题{index}", previous.get(key), index+1)
        data["follow"]["ignore_memory"] = ignore
        events = dict(frames(await client.post(URL, json=data)))
        previous[key] = events["done"]["turn_id"]
        return models[index].requests[0]["messages"]

    assert not notices(await send(a, 0))
    assert not notices(await send(b, 1))
    path = MEM + "/1?revision="
    for revision, city in [(1, "苏州"), (2, "成都")]:
        result = await client.put(path + str(revision), json=dict(PREF, content=city))
        assert result.status_code == 200
        if revision == 1:
            for index, key in [(2, a), (3, b)]:
                messages = await send(key, index)
                assert messages[-2] == notices(messages)[0]
                assert "苏州" in messages[-2]["content"] and PREF["content"] not in str(messages)
            assert not notices(await send(await create(client), 4))
    changed = await send(a, 5)
    assert len(notices(changed)) == 1 and "成都" in changed[-2]["content"]
    assert "苏州" not in str(changed)
    skipped = await send(a, 6, True)
    assert "成都" not in str(skipped) and not notices(skipped)
    assert (await client.delete(path + "3")).status_code == 200
    deleted = await send(a, 7)
    assert "成都" not in str(deleted) and not notices(deleted)


def test_boundary_summary_and_trimming(monkeypatch):
    now = datetime(2026, 1, 1)
    old, new = [SavedTurn(i, "q", "a", str(i), (), now + timedelta(days=i))
                for i in (-1, 1)]
    record = MemoryRecord(id=1, title="地点", category="preference", content="苏州",
                          revision=2, source="manual", created_at=old.created_at, updated_at=now)
    snapshot = Snapshot(memory_message([record]), 1, (record,))
    system = dict(role="system", content="系统")
    pair = [dict(role="user", content="q"), dict(role="assistant", content="a")]
    messages = [system, *pair, *pair]
    snapshot.insert_corrections(messages, [old, new])
    assert messages[3] == notices(messages)[0]
    summary = dict(role="user", name="history_summary", content="摘要")
    compressed = [system, summary, *pair]
    snapshot.insert_corrections(compressed, [new])
    assert compressed[2] == messages[3]
    long_record = record.model_copy(update={"content": "长" * 3000})
    long = Snapshot(memory_message([long_record]), 1, (long_record,))
    trimmed = [system, *pair]
    long.insert_corrections(trimmed, [old])
    assert "id=[1]" in trimmed[-1]["content"] and context.message_bytes(trimmed[-1]) <= 2048
    trimmed.insert(1, long.message)
    trimmed.append(dict(role="user", content="当前问题"))
    monkeypatch.setattr(context, "INPUT_BYTES", 1024)
    result = context.fit_context(trimmed, [])
    assert not notices(result) and result[-1] == trimmed[-1]
