import asyncio
from contextlib import closing
import sqlite3

from alembic import command
from pydantic import ValidationError
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.memory.repository import (
    MEMORY_BYTES, MemoryConflict, MemoryLimitExceeded, MemoryNotFound, create_memory,
    delete_memory, get_memory, list_memories, memory_message, update_memory,
)
from mailagent_desktop.memory.schemas import MemoryDraft
from mailagent_desktop.storage.database import create_engine, migration_config, upgrade_database


@pytest.mark.parametrize("start", ["e178b0ce57d1", "b90db5f7aa12"])
def test_memory_upgrade_and_downgrade(tmp_path, start):
    path = tmp_path / "before.sqlite3"
    config = migration_config(path)
    command.upgrade(config, start)
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO chat_conversations VALUES ('c','test','url','now','now')")
        db.execute("INSERT INTO chat_turns (conversation_id,request_id,question,answer,created_at)"
                   " VALUES ('c','r','问题','回答','now')")
        if start == "b90db5f7aa12":
            db.execute("INSERT INTO chat_summaries VALUES ('c',1,'{}',1,1,'now')")
        db.commit()
        upgrade_database(path)
        upgrade_database(path)
        assert db.execute("SELECT count(*) FROM memories").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='chat_summaries'").fetchone() == (0,)
        command.downgrade(config, "b90db5f7aa12")
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='chat_summaries'").fetchone() == (1,)
        assert not db.execute("PRAGMA table_info(memories)").fetchall()
        assert db.execute("SELECT question,answer FROM chat_turns").fetchone() == ("问题", "回答")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.fixture
async def sessions(tmp_path):
    path = tmp_path / "memory.sqlite3"
    upgrade_database(path)
    engine = create_engine(path)
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


def draft(content="优先南京"):
    return MemoryDraft(title=" 城市 ", category="preference", content=content)


@pytest.mark.parametrize("bad", [
    {"content": "  "}, {"title": " "}, {"category": "bogus"}, {"content": 123},
    {"title": "x" * 101}, {"account_id": 1}, {"revision": 2}, {"source": "ai"},
])
def test_validate(bad):
    with pytest.raises(ValidationError):
        MemoryDraft.model_validate({**draft().model_dump(), **bad})


@pytest.mark.anyio
async def test_global_crud(sessions):
    assert await list_memories(sessions) == []
    a = await create_memory(sessions, draft("  优先南京  "))
    b = await create_memory(sessions, draft("苏州"), source="ai")
    assert a.title == "城市" and a.content == "优先南京" and a.source == "manual"
    assert b.source == "ai" and a.revision == 1
    assert await update_memory(sessions, a.id, draft(), revision=1) == a
    updated = await update_memory(sessions, a.id, draft("杭州"), revision=1)
    assert updated.revision == 2 and updated.created_at == a.created_at
    assert updated.updated_at >= a.updated_at
    assert await list_memories(sessions) == [updated, b]
    assert await get_memory(sessions, a.id) == updated
    with pytest.raises(MemoryConflict):
        await delete_memory(sessions, a.id, revision=1)
    await delete_memory(sessions, b.id, revision=1)
    assert await get_memory(sessions, b.id) is None
    c = await create_memory(sessions, draft("上海"))
    assert c.id > b.id
    with pytest.raises(MemoryNotFound):
        await update_memory(sessions, b.id, draft(), revision=1)
    assert await list_memories(sessions) == [updated, c]


@pytest.mark.anyio
async def test_exact_budget_and_rollback(sessions):
    a = await create_memory(sessions, draft('中文"\\'))
    message = memory_message([a])
    assert all(k not in message["content"] for k in ["revision", "updated_at", "source"])
    content = a.content + "x" * (MEMORY_BYTES - message_bytes(message))
    full = await update_memory(sessions, a.id, draft(content), revision=1)
    assert message_bytes(memory_message([full])) == MEMORY_BYTES
    with pytest.raises(MemoryLimitExceeded):
        await update_memory(sessions, a.id, draft(content + "x"), revision=2)
    with pytest.raises(MemoryLimitExceeded):
        await create_memory(sessions, draft())
    assert await list_memories(sessions) == [full]
    await delete_memory(sessions, a.id, revision=2)
    assert await list_memories(sessions) == []


@pytest.mark.anyio
async def test_concurrent_changes(sessions):
    results = await asyncio.gather(*(create_memory(sessions, draft(char * 3000))
                                     for char in ("中", "文")), return_exceptions=True)
    assert sum(isinstance(r, MemoryLimitExceeded) for r in results) == 1
    a, = await list_memories(sessions)
    results = await asyncio.gather(*(update_memory(sessions, a.id, draft(city), revision=1)
                                     for city in ("南京", "上海")), return_exceptions=True)
    assert sum(isinstance(r, MemoryConflict) for r in results) == 1
    assert (await get_memory(sessions, a.id)).revision == 2
