import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import delete, select, update

from mailagent_desktop.assistant.history import (
    HistoryConflict, HistoryScope, create_conversation, load_history, save_turn,
)
from mailagent_desktop.assistant.models import (
    AIGrant, ChatConversation, ChatTurn, ChatTurnSource, ModelSettings,
)
from mailagent_desktop.assistant.tools import MailSource
from mailagent_desktop.email_accounts.service import remove_qq
from mailagent_desktop.emails.models import Email, EmailSyncState
from mailagent_desktop.storage.database import migration_config
from test_mail_tools import sessions

pytestmark = pytest.mark.anyio
C, A = MailSource(1, 3, 7), MailSource(1, 1, 7)


@pytest.fixture
async def scope(sessions):
    async with sessions() as db:
        revision = await db.scalar(select(ModelSettings.revision))
    return HistoryScope(frozenset({1, 2}), revision)


async def save(sessions, scope, key, req="r1", previous=None, sources=(C, A), question="面试"):
    return await save_turn(sessions, scope, key, request_id=req, expected_last_turn_id=previous,
                           question=question, answer="C 和 A", sources=sources)


async def test_turn_order_and_invalidation(sessions, scope):
    key = await create_conversation(sessions, scope)
    last = await save(sessions, scope, key, sources=(C, A, C))
    assert (await load_history(sessions, scope, key))[0].sources == (C, A)
    async with sessions.begin() as db:
        await db.execute(delete(Email).where(Email.id == 3))
    assert (await load_history(sessions, scope, key))[0].sources == (None, A)
    async with sessions.begin() as db:
        await db.execute(update(EmailSyncState).where(EmailSyncState.email_account_id == 1).values(uid_validity=8))
    assert (await load_history(sessions, scope, key))[0].sources == (None, None)
    for n in range(2, 9):
        last = await save(sessions, scope, key, f"r{n}", last, (), f"第{n}轮")
    history = await load_history(sessions, scope, key)
    assert [t.question for t in history] == ["面试"] + [f"第{i}轮" for i in range(2, 9)]


async def test_concurrent_retry_and_stale_write(sessions, scope):
    key = await create_conversation(sessions, scope)
    x, y = await asyncio.gather(save(sessions, scope, key), save(sessions, scope, key))
    assert x == y
    with pytest.raises(HistoryConflict):
        await save(sessions, scope, key, question="其他问题")
    with pytest.raises(HistoryConflict):
        await save(sessions, scope, key, "r2")
    assert len(await load_history(sessions, scope, key)) == 1


async def test_source_failure_rolls_back(sessions, scope):
    key = await create_conversation(sessions, scope)
    with pytest.raises(HistoryConflict):
        await save(sessions, scope, key, sources=(A, MailSource(1, 16, 6)))
    with pytest.raises(PermissionError):
        await save(sessions, scope, key, sources=(MailSource(3, 15, 7),))
    assert await load_history(sessions, scope, key) == []
    async with sessions() as db:
        assert (await db.get(ChatConversation, key)).title == "新会话"
        assert not await db.scalar(select(ChatTurnSource))


@pytest.mark.parametrize("change", ["revoke", "endpoint", "revision", "narrow"])
async def test_recheck_access(sessions, scope, change):
    key = await create_conversation(sessions, scope)
    last = await save(sessions, scope, key)
    async with sessions.begin() as db:
        if change == "revoke":
            await db.execute(delete(AIGrant).where(AIGrant.account_id == 2))
        elif change == "endpoint":
            await db.execute(update(ModelSettings).values(base_url="https://other.example.test"))
        elif change == "revision":
            await db.execute(update(ModelSettings).values(revision="new"))
        else:
            scope = HistoryScope(frozenset({1}), scope.revision)
    with pytest.raises(PermissionError):
        await load_history(sessions, scope, key)
    with pytest.raises(PermissionError):
        await save(sessions, scope, key, "r2", last)


async def test_remove_account_deletes_mixed_history_only(sessions, scope):
    key = await create_conversation(sessions, scope)
    await save(sessions, scope, key)
    other = HistoryScope(frozenset({1}), scope.revision)
    keep = await create_conversation(sessions, other)
    await save(sessions, other, keep)
    async with sessions() as db:
        assert await remove_qq(db, 2, False) == []
    async with sessions() as db:
        assert await db.get(ChatConversation, key) is None
        assert list(await db.scalars(select(ChatTurn.conversation_id))) == [keep]
        assert len(list(await db.scalars(select(ChatTurnSource)))) == 2
    assert len(await load_history(sessions, other, keep)) == 1


async def test_migration_preserves_mail(sessions, scope):
    path = sessions.kw["bind"].url.database
    config = migration_config(Path(path))
    await save(sessions, scope, await create_conversation(sessions, scope))
    with closing(sqlite3.connect(path)) as db:
        # 降级会移除 ref，重新升级时只比较旧版已有的列。
        columns = [r[1] for r in db.execute("PRAGMA table_info(emails)") if r[1] != "ref"]
        query = "SELECT " + ", ".join(columns) + " FROM emails ORDER BY id"
        before = db.execute(query).fetchall()
        command.downgrade(config, "ba31a09dd222")
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'chat_%'").fetchall()
        command.upgrade(config, "head")
        assert db.execute(query).fetchall() == before
        assert db.execute("SELECT count(*) FROM chat_turns").fetchone() == (0,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_email_ref_upgrade_preserves_history_and_bodies(sessions, scope):
    config = migration_config(Path(sessions.kw["bind"].url.database))
    key = await create_conversation(sessions, scope)
    await save(sessions, scope, key)
    command.downgrade(config, "c348ef6187bc")
    with closing(sqlite3.connect(sessions.kw["bind"].url.database)) as db:
        bodies = db.execute("SELECT * FROM email_bodies ORDER BY email_id").fetchall()
        command.upgrade(config, "head")
        refs = dict(db.execute("SELECT id, ref FROM emails"))
        assert len(refs) == len(set(refs.values())) == 16
        assert all(len(ref) == 17 and ref.startswith("M") for ref in refs.values())
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE emails SET ref=? WHERE id=2", (refs[1],))
        db.rollback()
        command.upgrade(config, "head")
        assert dict(db.execute("SELECT id, ref FROM emails")) == refs
        assert db.execute("SELECT * FROM email_bodies ORDER BY email_id").fetchall() == bodies
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    turns = await load_history(sessions, scope, key)
    assert [s.ref for s in turns[0].sources] == [refs[3], refs[1]]


async def test_history_exact_bytes_and_contiguous_suffix(sessions, scope, monkeypatch):
    from mailagent_desktop.assistant import history

    key = await create_conversation(sessions, scope)
    first = await save(sessions, scope, key, sources=())
    q = '中文 "😀" ' + chr(10) + chr(92)
    middle = await save(sessions, scope, key, "second", first, question=q)
    latest = await save(sessions, scope, key, "third", middle, sources=())
    size = history.turn_bytes(q, "C 和 A", (C, A)) + history.turn_bytes("面试", "C 和 A", ())
    monkeypatch.setattr(history, "HISTORY_BYTES", size)
    assert [t.id for t in await load_history(sessions, scope, key)] == [middle, latest]
    monkeypatch.setattr(history, "HISTORY_BYTES", size - 1)
    assert [t.id for t in await load_history(sessions, scope, key)] == [latest]
    async with sessions.begin() as db:
        await db.execute(delete(Email).where(Email.id == 3))
    turns = await load_history(sessions, scope, key)
    assert [t.id for t in turns] == [middle, latest] and turns[0].sources == (None, A)


async def test_history_walks_multiple_batches(sessions, scope):
    key = await create_conversation(sessions, scope)
    last = None
    for n in range(70):
        last = await save(sessions, scope, key, str(n), last, sources=())
    turns = await load_history(sessions, scope, key)
    assert [t.request_id for t in turns] == [str(n) for n in range(70)]


async def test_inline_offsets_survive_deletion_and_rollback(sessions, scope):
    from mailagent_desktop.assistant.history import conversation_page
    from mailagent_desktop.assistant.citations import citation_groups
    key = await create_conversation(sessions, scope)
    last = await save(sessions, scope, key, sources=())
    params = dict(request_id="r2", expected_last_turn_id=last, question="面试？",
                  answer="📧改期 \n原通知", sources=(C, A))
    with pytest.raises(ValueError):
        await save_turn(sessions, scope, key, **params, parts=[params["answer"], 3])
    assert len(await load_history(sessions, scope, key)) == 1
    parts = ["📧改期", 1, " ", 2, "\n原通知", 1]
    await save_turn(sessions, scope, key, **params, parts=parts)
    async with sessions.begin() as db:
        await db.execute(delete(Email).where(Email.id == 3))
    old, new = (await conversation_page(sessions, key))["turns"]
    assert "parts" not in old and new["parts"] == parts
    assert new["cards"][0] is None and new["cards"][1]["id"] == 1
    assert citation_groups(new["parts"]) == [[1, 2], [1]]


def test_offsets_migration(tmp_path):
    path = tmp_path / "history.db"
    config = migration_config(path)
    command.upgrade(config, "ee835bcc293d")
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO chat_conversations VALUES ('c','test','url','now','now')")
        db.execute("INSERT INTO chat_turns (conversation_id,request_id,question,answer,created_at)"
                   " VALUES ('c','r','问题','回答','now')")
        db.commit()
    command.upgrade(config, "af671ec02c15")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT answer,citation_offsets FROM chat_turns").fetchone() == ("回答", None)
    command.downgrade(config, "ee835bcc293d")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT answer FROM chat_turns").fetchone() == ("回答",)
