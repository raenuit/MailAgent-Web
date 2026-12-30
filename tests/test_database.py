import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.models import ChatContextItem, ChatContextState, ChatConversation, ChatTurn, ModelSettings
from mailagent_desktop.config import database_path
from mailagent_desktop.memory.models import Memory, MemorySettings
from mailagent_desktop.storage.database import create_engine, init_database


@pytest.fixture
def path(tmp_path):
    db_path = tmp_path / "临时库" / "mailagent_mcp.sqlite3"
    init_database(db_path)
    return db_path


def test_database_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MAILAGENT_DATA_DIR", raising=False)
    assert database_path() == Path(__file__).resolve().parents[1] / "data" / "mailagent_mcp.sqlite3"
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    assert database_path() == tmp_path.resolve() / "mailagent_mcp.sqlite3"


def test_seven_table_schema_and_idempotency(path):
    init_database(path)
    db = sqlite3.connect(path)
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables - {"sqlite_sequence"} == {
            "model_settings",
            "chat_conversations",
            "chat_turns",
            "chat_context_state",
            "chat_context_items",
            "digest_settings",
            "memories",
            "memory_settings",
        }
        assert db.execute("SELECT id, enabled, confirmed_base_url, revision FROM memory_settings").fetchall() == [
            (1, 0, None, 1)
        ]
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        db.close()


def test_wal_upgrade_from_delete(path):
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
    db.close()
    init_database(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    db.close()


@pytest.mark.anyio
async def test_wal_reader_and_cascade(path):
    engine = create_engine(path)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as reader:
            assert await reader.scalar(text("PRAGMA journal_mode")) == "wal"
            assert await reader.scalar(text("PRAGMA foreign_keys")) == 1
            assert await reader.scalar(text("PRAGMA busy_timeout")) == 5000
            count = select(func.count()).select_from(ChatConversation)
            assert await reader.scalar(count) == 0
            async with sessions.begin() as writer:
                writer.add(ModelSettings(id=1, revision="r1", base_url="http://127.0.0.1:8000/v1",
                                         model="m", key_ciphertext=b""))
                writer.add(ChatConversation(id="c1", title="测试", confirmed_base_url="http://127.0.0.1:8000/v1"))
                await writer.flush()
                writer.add(ChatTurn(conversation_id="c1", request_id="r1", question="q", answer="a"))
                writer.add(ChatContextState(conversation_id="c1"))
                writer.add(ChatContextItem(conversation_id="c1", seq=1, role="user", payload_json='{"role":"user","content":"q"}'))
            assert await reader.scalar(count) == 0
            await reader.rollback()
            assert await reader.scalar(count) == 1

        with pytest.raises(IntegrityError):
            async with sessions.begin() as s:
                s.add(ChatTurn(conversation_id="missing", request_id="r2", question="q", answer="a"))

        with pytest.raises(IntegrityError):
            async with sessions.begin() as s:
                s.add(Memory(title="bad", category="preference", content="x", source="manual", revision=0))

        async with sessions.begin() as s:
            await s.execute(delete(ChatConversation).where(ChatConversation.id == "c1"))
            for table in (ChatTurn, ChatContextState, ChatContextItem):
                assert await s.scalar(select(func.count()).select_from(table)) == 0
            assert not (await s.execute(text("PRAGMA foreign_key_check"))).all()
            assert (await s.get(MemorySettings, 1)).revision == 1
    finally:
        await engine.dispose()
