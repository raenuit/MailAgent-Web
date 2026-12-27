"""全局记忆的本地读写。调用方只提交用户已确认的内容。"""
import json
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.assistant.models import ModelSettings
from mailagent_desktop.storage.database import utc_now

from .matching import content_key
from .models import Memory, MemorySettings
from .schemas import MemoryChange, MemoryDraft, MemoryOverview, MemoryRecord, MemorySwitch

Sessions = async_sessionmaker[AsyncSession]
MEMORY_BYTES = 16 * 1024


class MemoryNotFound(LookupError):
    pass


class MemoryConflict(Exception):
    pass


class MemoryStale(MemoryConflict):
    def __init__(self, row: Memory):
        super().__init__("这条记忆已被修改，未覆盖最新内容")
        self.current = MemoryRecord.model_validate(row, from_attributes=True)


class MemoryDuplicate(MemoryConflict):
    pass


class MemoryLimitExceeded(ValueError):
    pass


def memory_message(records: list[MemoryRecord]) -> dict[str, str]:
    """用于计量与多轮问答。固定顺序，避免把版本号、来源和时间戳发给模型。"""
    items = [{"id": r.id, "category": r.category, "title": r.title, "content": r.content}
             for r in records]
    return {"role": "user", "name": "user_memory",
            "content": "【已确认的用户长期记忆】\n" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))}


async def _records(db: AsyncSession, *, archived=False) -> list[MemoryRecord]:
    condition = Memory.archived_at.is_not(None) if archived else Memory.archived_at.is_(None)
    rows = await db.scalars(select(Memory).where(condition).order_by(Memory.id))
    return [MemoryRecord.model_validate(row, from_attributes=True) for row in rows]


async def list_memories(sessions: Sessions) -> list[MemoryRecord]:
    async with sessions() as db:
        return await _records(db)


async def get_memory(sessions: Sessions, memory_id: int) -> MemoryRecord | None:
    async with sessions() as db:
        row = await db.get(Memory, memory_id)
        return MemoryRecord.model_validate(row, from_attributes=True) if row else None


async def _checked(db: AsyncSession, memory_id: int, revision: int) -> Memory:
    row = await db.get(Memory, memory_id)
    if row is None:
        raise MemoryNotFound("记忆不存在或已删除")
    if row.revision != revision:
        raise MemoryStale(row)
    return row


async def _save(db: AsyncSession, row: Memory) -> MemoryRecord:
    # flush 后拿到真实 ID。计量和写入共用写事务，超预算时连本次修改一起回滚。
    await db.flush()
    records = await _records(db)
    key = content_key(row.content)
    if any(r.id != row.id and content_key(r.content) == key for r in records):
        raise MemoryDuplicate("相同内容已存在，请修改内容或查看已有记忆")
    if _used_bytes(records) > MEMORY_BYTES:
        raise MemoryLimitExceeded("长期记忆总量超过 16 KiB，请缩短内容或整理已有记忆")
    return MemoryRecord.model_validate(row, from_attributes=True)


async def create_memory(sessions: Sessions, draft: MemoryDraft, *,
                        source: Literal["manual", "ai"] = "manual") -> MemoryRecord:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = Memory(title=draft.title, category=draft.category, content=draft.content, source=source)
        db.add(row)
        return await _save(db, row)


async def update_memory(sessions: Sessions, memory_id: int, draft: MemoryDraft, *,
                        revision: int) -> MemoryRecord:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        return await replace_memory(db, memory_id, draft, revision)


async def replace_memory(db: AsyncSession, memory_id: int, draft: MemoryDraft, revision: int) -> MemoryRecord:
    """手动编辑和建议确认共用，调用方已经持有写事务。"""
    row = await _checked(db, memory_id, revision)
    if row.archived_at:
        raise MemoryConflict("请先恢复已归档记忆。")
    if (row.title, row.category, row.content) == (draft.title, draft.category, draft.content):
        return MemoryRecord.model_validate(row, from_attributes=True)
    row.title, row.category, row.content = draft.title, draft.category, draft.content
    row.updated_at = utc_now()
    row.revision += 1
    return await _save(db, row)


async def delete_memory(sessions: Sessions, memory_id: int, *, revision: int) -> None:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = await _checked(db, memory_id, revision)
        await db.delete(row)


def _used_bytes(records: list[MemoryRecord]) -> int:
    return message_bytes(memory_message(records)) if records else 0


async def memory_overview(sessions: Sessions) -> MemoryOverview:
    async with sessions() as db:
        settings = await db.get_one(MemorySettings, 1)
        items = await _records(db)
        url = await db.scalar(select(ModelSettings.base_url).where(ModelSettings.id == 1))
        enabled = settings.enabled and bool(url) and settings.confirmed_base_url == url
        return MemoryOverview(base_url=url, settings=MemorySwitch(enabled=enabled, revision=settings.revision),
                              items=items, archived=await _records(db, archived=True),
                              used_bytes=_used_bytes(items), limit_bytes=MEMORY_BYTES)


async def set_memory_enabled(sessions: Sessions, change: MemoryChange) -> None:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        settings = await db.get_one(MemorySettings, 1)
        if settings.revision != change.revision:
            raise MemoryConflict("开关已在其他页面更新，请刷新后重试")
        target = change.confirmed_base_url if change.enabled else None
        if change.enabled:
            url = await db.scalar(select(ModelSettings.base_url).where(ModelSettings.id == 1))
            if not url or target != url:
                raise MemoryConflict("请刷新后确认当前模型服务地址")
        if settings.enabled != change.enabled or settings.confirmed_base_url != target:
            settings.enabled = change.enabled
            settings.confirmed_base_url = target
            settings.revision += 1


async def revoke_memory(db: AsyncSession) -> None:
    settings = await db.get_one(MemorySettings, 1)
    settings.enabled = False
    settings.confirmed_base_url = None
    settings.revision += 1


async def restore(sessions, memory_id, revision):
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = await _checked(db, memory_id, revision)
        if not row.archived_at:
            raise MemoryConflict("这条记忆已恢复。")
        row.archived_at = None
        row.revision += 1
        row.updated_at = utc_now()
        await _save(db, row)
