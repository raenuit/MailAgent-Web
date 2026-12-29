import asyncio

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.history import (
    HistoryConflict, HistoryScope, create_conversation, load_history, save_turn, turn_bytes,
)
from mailagent_desktop.assistant.models import ModelSettings
from mailagent_desktop.storage.database import create_engine, init_database

pytestmark = pytest.mark.anyio


@pytest.fixture
async def sessions(tmp_path):
    path = tmp_path / "history.sqlite3"
    init_database(path)
    engine = create_engine(path)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as db:
            db.add(ModelSettings(id=1, revision="r1", base_url="http://127.0.0.1:8000/v1",
                                 model="mock", key_ciphertext=b""))
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def scope():
    return HistoryScope("r1")


async def save(sessions, scope, key, req="r1", previous=None, question="面试"):
    return await save_turn(sessions, scope, key, request_id=req, expected_last_turn_id=previous,
                           question=question, answer="回答")


async def test_turn_order_and_concurrent_retry(sessions, scope):
    key = await create_conversation(sessions, scope)
    x, y = await asyncio.gather(save(sessions, scope, key), save(sessions, scope, key))
    assert x == y
    with pytest.raises(HistoryConflict):
        await save(sessions, scope, key, question="其他问题")
    with pytest.raises(HistoryConflict):
        await save(sessions, scope, key, "r2")
    last = x
    for n in range(2, 9):
        last = await save(sessions, scope, key, f"r{n}", last, f"第{n}轮")
    history = await load_history(sessions, scope, key)
    assert [t.question for t in history] == ["面试"] + [f"第{i}轮" for i in range(2, 9)]


@pytest.mark.parametrize("change", ["endpoint", "revision"])
async def test_recheck_access(sessions, scope, change):
    key = await create_conversation(sessions, scope)
    last = await save(sessions, scope, key)
    async with sessions.begin() as db:
        if change == "endpoint":
            await db.execute(update(ModelSettings).values(base_url="https://other.example.test"))
        else:
            await db.execute(update(ModelSettings).values(revision="new"))
    with pytest.raises(PermissionError):
        await load_history(sessions, scope, key)
    with pytest.raises(PermissionError):
        await save(sessions, scope, key, "r2", last)


async def test_history_exact_bytes_and_multiple_batches(sessions, scope, monkeypatch):
    from mailagent_desktop.assistant import history

    key = await create_conversation(sessions, scope)
    first = await save(sessions, scope, key)
    q = '中文 "😀" ' + chr(10) + chr(92)
    middle = await save(sessions, scope, key, "second", first, question=q)
    latest = await save(sessions, scope, key, "third", middle)
    size = turn_bytes(q, "回答") + turn_bytes("面试", "回答")
    monkeypatch.setattr(history, "HISTORY_BYTES", size)
    assert [t.id for t in await load_history(sessions, scope, key)] == [middle, latest]
    monkeypatch.setattr(history, "HISTORY_BYTES", size - 1)
    assert [t.id for t in await load_history(sessions, scope, key)] == [latest]

    monkeypatch.setattr(history, "HISTORY_BYTES", 64 * 1024)
    key2 = await create_conversation(sessions, scope)
    last = None
    for n in range(70):
        last = await save(sessions, scope, key2, str(n), last)
    turns = await load_history(sessions, scope, key2)
    assert [t.request_id for t in turns] == [str(n) for n in range(70)]
