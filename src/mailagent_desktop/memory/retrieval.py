"""多轮问答专用。只在确认的目的地址和当前授权范围内使用。"""
from dataclasses import dataclass
import json

from sqlalchemy import select

from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.assistant.models import ModelSettings

from .schemas import MemoryRecord
from .models import MemorySettings
from .repository import MEMORY_BYTES, _records, memory_message


class MemoryChanged(PermissionError):
    pass


@dataclass(frozen=True)
class Snapshot:
    message: dict[str, str] | None
    consent_revision: int
    records: tuple[MemoryRecord, ...]

    def insert_corrections(self, messages, turns):
        """按问答落库时间定位最新更正。不保存旧值，不修改原会话或摘要。"""
        # 当前 messages 为 system、可选摘要、若干完整问答。先算好位置再逆序插入。
        start = len(messages) - 2 * len(turns)
        summary = messages[start - 1].get("name") == "history_summary"
        changes = {}
        for record in self.records:
            if record.revision < 2:
                continue
            before = sum(t.created_at is not None and t.created_at < record.updated_at for t in turns)
            if before or summary:
                changes.setdefault(start + 2 * before, []).append(record)
        # 提醒是额外的上下文。优先保留最近的完整更正，超长时只引用前置记忆编号。
        remaining = 2048
        for index in sorted(changes, reverse=True):
            items = [{"id": r.id, "content": r.content} for r in changes[index]]
            notice = {
                "role": "user", "name": "memory_correction",
                "content": "【长期记忆更正】当前确认值\n" + json.dumps(
                    items, ensure_ascii=False, separators=(",", ":")),
            }
            if message_bytes(notice) > remaining:
                ids = [r.id for r in changes[index]]
                notice["content"] = f"【长期记忆更正】请核对前置记忆中的最新值，id={ids}"
            if message_bytes(notice) <= remaining:
                messages.insert(index, notice)
                remaining -= message_bytes(notice)

    async def verify_consent(self, db, endpoint: str) -> None:
        """只复核发送授权。记录的版本留给确认写入时检查。"""
        settings = await db.get_one(MemorySettings, 1)
        if (not settings.enabled or settings.confirmed_base_url != endpoint
                or settings.revision != self.consent_revision):
            raise MemoryChanged("长期记忆开关或授权已变化，请重新提问")


async def load_snapshot(sessions, model_revision: str) -> Snapshot | None:
    async with sessions() as db:
        settings = await db.get_one(MemorySettings, 1)
        if not settings.enabled:
            return None
        endpoint = await db.scalar(select(ModelSettings.base_url).where(
            ModelSettings.id == 1, ModelSettings.revision == model_revision))
        if not endpoint or settings.confirmed_base_url != endpoint:
            raise MemoryChanged("请在长期记忆中重新确认模型服务地址")
        records = await _records(db)
        if not records:
            return Snapshot(None, settings.revision, ())
        message = memory_message(records)
        if message_bytes(message) > MEMORY_BYTES:
            raise MemoryChanged("长期记忆超过 16 KiB，请整理后再使用")
        return Snapshot(message, settings.revision, tuple(records))
