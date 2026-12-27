from datetime import UTC, datetime, timedelta, timezone
import sqlite3
from pathlib import Path

from alembic import command
import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.config import database_path
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.models import Email, EmailBody, EmailSyncState
from mailagent_desktop.storage.database import create_engine, migration_config, upgrade_database

STAMP = datetime(2026, 12, 13, 8, 30, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "临时库" / "mailagent.sqlite3"
    upgrade_database(path)
    return path


def account(name="a"):
    return EmailAccount(provider="qq", email=f"{name}@example.org", account_key=name,
                        auth_type="app_password", credential_ciphertext=b"test-only")


def mail(uid=1, owner=1, version=5):
    return Email(email_account_id=owner, uid_validity=version, uid=uid,
                 recipients=["收件人 <test@example.org>"], received_at=STAMP)


def test_database_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MAILAGENT_DATA_DIR", raising=False)
    assert database_path() == Path(__file__).resolve().parents[1] / "data" / "mailagent.sqlite3"
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    assert database_path() == tmp_path.resolve() / "mailagent.sqlite3"


def test_migrations(path):
    config = migration_config(path)
    command.check(config)
    db = sqlite3.connect(path)
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables - {"sqlite_sequence", "alembic_version"} == {
            "email_accounts", "emails", "email_sync_states", "email_bodies", "email_attachments",
            "model_settings", "ai_grants", "chat_conversations", "chat_conversation_accounts",
            "chat_turns", "chat_turn_sources", "memories", "memory_settings", "email_drafts",
            "draft_creations", "chat_turn_drafts", "send_attempts",
            "chat_context_state", "chat_context_items", "chat_context_sources", "style_samples"}
        for index in ("ix_emails_account_inbox", "ix_emails_inbox"):
            columns = [(r[2], r[3]) for r in db.execute(f"PRAGMA index_xinfo({index})") if r[5]]
            assert columns == ([("email_account_id", 0)] if "account" in index else []) + [
                ("received_at", 1), ("id", 1)]
        command.downgrade(config, "base")
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'email%'").fetchall()
        command.upgrade(config, "head")
        command.check(config)
    finally:
        db.close()


@pytest.fixture
async def sessions(path):
    engine = create_engine(path)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            s.add_all([account(), account("b")])
        yield factory
    finally:
        await engine.dispose()


def test_wal_upgrade_from_delete(path):
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
    db.close()
    upgrade_database(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    db.close()


@pytest.mark.anyio
async def test_wal_reader_keeps_snapshot_while_writer_commits(sessions):
    count = select(func.count()).select_from(Email)
    async with sessions() as reader:
        assert await reader.scalar(text("PRAGMA journal_mode")) == "wal"
        assert await reader.scalar(text("PRAGMA foreign_keys")) == 1
        assert await reader.scalar(text("PRAGMA busy_timeout")) == 5000
        assert await reader.scalar(count) == 0
        async with sessions.begin() as writer:
            await writer.execute(text("PRAGMA busy_timeout = 100"))
            writer.add(mail())
        # 另一个连接已经提交，原读事务仍保持旧快照。
        assert await reader.scalar(count) == 0
        await reader.rollback()
        assert await reader.scalar(count) == 1


@pytest.mark.anyio
async def test_reopen(path, sessions):
    async with sessions.begin() as s:
        s.add(mail())
        await s.flush()
        s.add(EmailBody(email_id=1, body_text=""))
    upgrade_database(path)
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT received_at, recipients FROM emails").fetchone() == (
            "2026-12-13 00:30:00.000000", '["收件人 <test@example.org>"]')
    finally:
        db.close()
    async with sessions() as s:
        item = await s.get(Email, 1)
        assert item.received_at == STAMP.astimezone(UTC).replace(tzinfo=None)
        assert item.recipients == ["收件人 <test@example.org>"]
        assert (await s.get(EmailBody, 1)).body_text == ""


@pytest.mark.anyio
async def test_constraints_and_cascade(sessions):
    async with sessions() as first, sessions() as second:
        for s in (first, second):
            assert await s.scalar(text("PRAGMA foreign_keys")) == 1
    async with sessions.begin() as s:
        s.add_all([mail(), mail(owner=2), mail(version=6)])
        s.add(EmailSyncState(email_account_id=1, uid_validity=5, last_synced_at=STAMP))
        await s.flush()
        s.add(EmailBody(email_id=1, body_text="测试"))
    invalid = [account(), mail(), mail(0), mail(2**32), mail(version=0), mail(owner=99),
               EmailBody(email_id=99, body_text=""), EmailBody(email_id=1, body_text="重复"),
               EmailSyncState(email_account_id=1, uid_validity=5, last_synced_at=STAMP)]
    for row in invalid:
        with pytest.raises(IntegrityError):
            async with sessions.begin() as s:
                s.add(row)
    with pytest.raises(StatementError, match="字符串数组"):
        async with sessions.begin() as s:
            item = mail(2)
            item.recipients = [123]
            s.add(item)
    async with sessions.begin() as s:
        await s.execute(delete(EmailAccount).where(EmailAccount.id == 1))
        assert (await s.scalars(select(Email.email_account_id))).all() == [2]
        for table in (EmailBody, EmailSyncState):
            assert await s.scalar(select(func.count()).select_from(table)) == 0
        assert not (await s.execute(text("PRAGMA foreign_key_check"))).all()
        new = mail(2, owner=2)
        s.add(new)
        await s.flush()
        assert new.id > 3


@pytest.mark.anyio
async def test_cursor_error_rolls_back_entire_batch(sessions):
    with pytest.raises(IntegrityError, match="ck_sync_oldest"):
        async with sessions.begin() as s:
            s.add_all(mail(i) for i in range(1, 21))
            await s.flush()
            s.add(EmailSyncState(email_account_id=1, uid_validity=5, last_uid=20,
                                 oldest_uid=21, last_synced_at=STAMP))
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Email)) == 0
        assert await s.scalar(select(func.count()).select_from(EmailSyncState)) == 0


@pytest.mark.anyio
async def test_upgrade_preserves_old_body(tmp_path):
    path = tmp_path / "upgrade.sqlite3"
    config = migration_config(path)
    command.upgrade(config, "0d3db5758da7")
    engine = create_engine(path)
    try:
        async with async_sessionmaker(engine).begin() as db:
            # 用旧表字段准备历史数据，避免新 ORM 的 RETURNING 引用尚未迁移的字段。
            await db.execute(text("""
                INSERT INTO email_accounts(provider, email, account_key, auth_type, credential_ciphertext,
                                           created_at, updated_at)
                VALUES('qq', 'old@example.org', 'old', 'app_password', X'01', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """))
            await db.execute(text("""
                INSERT INTO emails(email_account_id, uid_validity, uid, received_at, created_at)
                VALUES(1, 5, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """))
            db.add(EmailBody(email_id=1, body_text="旧版正文"))
    finally:
        await engine.dispose()
    upgrade_database(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM email_drafts").fetchone() == (0,)
        assert "auto_sync_minutes" not in {row[1] for row in db.execute("PRAGMA table_info(email_accounts)")}
        assert db.execute("""SELECT parts_checked, body_text, reply_headers_checked, reply_to FROM emails
                          JOIN email_bodies ON emails.id=email_bodies.email_id""").fetchone() == (0, "旧版正文", 0, None)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_upgrade_single_draft_link(tmp_path):
    path = tmp_path / "links.sqlite3"
    config = migration_config(path)
    command.upgrade(config, "b6ad823fc1e9")
    with sqlite3.connect(path) as db:
        db.executescript("""
            INSERT INTO chat_conversations(id,title,confirmed_base_url,created_at,updated_at)
            VALUES ('c','title','offline',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
            INSERT INTO chat_turns(id,conversation_id,request_id,question,answer,created_at)
            VALUES (1,'c','r','question','answer',CURRENT_TIMESTAMP);
            INSERT INTO email_drafts(id,is_reply,ciphertext,created_at,updated_at)
            VALUES ('d1',0,X'01',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),
                   ('d2',0,X'02',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
            INSERT INTO chat_turn_drafts VALUES (1,'d1');
        """)
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM chat_turn_drafts").fetchall() == [(1, "d1", 1)]
        db.execute("INSERT INTO chat_turn_drafts VALUES (1,'d2',2)")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(RuntimeError, match="无损回退"):
        command.downgrade(config, "b6ad823fc1e9")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM chat_turn_drafts").fetchone() == (2,)
