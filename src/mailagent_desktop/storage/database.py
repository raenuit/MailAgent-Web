from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import URL, Engine, Text, TypeDecorator, create_engine as create_sync_engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class UTCText(TypeDecorator[datetime]):
    """沿用无时区 UTC 约定，按固定微秒精度写入 SQLite。"""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value.isoformat(sep=" ", timespec="microseconds")

    def process_result_value(self, value, dialect):
        return datetime.fromisoformat(value) if value is not None else None


def configure_sqlite(engine: Engine, *, migrating: bool = False) -> None:
    @event.listens_for(engine, "connect")
    def configure(connection, _):
        # 由 SQLAlchemy 显式开始事务，确保 DDL 和查询也受事务保护。
        connection.isolation_level = None
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA foreign_keys")
            if cursor.fetchone() != (1,):
                raise RuntimeError("SQLite 外键未启用")
            cursor.execute("PRAGMA busy_timeout = 5000")
            # WAL 持久保存在库中。初始化时设置，业务连接只检查，避免重复切换。
            cursor.execute("PRAGMA journal_mode = WAL" if migrating else "PRAGMA journal_mode")
            if cursor.fetchone() != ("wal",):
                raise RuntimeError("SQLite 未启用 WAL，请检查数据库目录是否可写并支持共享内存")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def begin(connection):
        immediate = migrating or connection.get_execution_options().get("immediate")
        connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")


def create_engine(path: Path) -> AsyncEngine:
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)),
                                 hide_parameters=True)
    configure_sqlite(engine.sync_engine)
    return engine


def init_database(path: Path) -> None:
    """初始化瘦身后的 8 表 SQLite 数据库（幂等），绝不触碰旧版 mailagent.sqlite3。"""
    from mailagent_desktop.assistant import models as _assistant_models  # noqa: F401
    from mailagent_desktop.assistant.digest import DEFAULT_DIGEST_PROMPT
    from mailagent_desktop.memory import models as _memory_models  # noqa: F401

    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_sync_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)
    configure_sqlite(engine, migrating=True)
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            conn.execute(text(
                "INSERT OR IGNORE INTO memory_settings (id, enabled, confirmed_base_url, revision) "
                "VALUES (1, 0, NULL, 1)"
            ))
            now_text = utc_now().isoformat(sep=" ", timespec="microseconds")
            conn.execute(
                text(
                    "INSERT OR IGNORE INTO digest_settings "
                    "(id, enabled, time_hhmm, catch_up, prompt, updated_at) "
                    "VALUES (1, 0, '09:00', 1, :prompt, :now)"
                ),
                {"prompt": DEFAULT_DIGEST_PROMPT, "now": now_text},
            )
    finally:
        engine.dispose()
