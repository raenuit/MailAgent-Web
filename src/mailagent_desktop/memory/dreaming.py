"""一次整理固定一份输入。任务只读，只有审核事务能更新逐轮进度。"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import logging
from secrets import token_hex
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from mailagent_desktop.assistant.models import ChatConversation, ChatTurn, ModelSettings
from .filtering import eligible
from .models import MemorySettings
from .repository import MemoryConflict, _records
from .schemas import MemoryRecord

MAX_TURNS = 60
MAX_CALLS = 13
logger = logging.getLogger(__name__)


class Options(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    scope: Literal["pending", "legacy", "memories"] = "pending"


@dataclass(frozen=True)
class Turn:
    id: int
    conversation: str
    created: datetime
    question: str
    answer: str


async def _consent(db):
    settings = await db.get_one(MemorySettings, 1)
    model = await db.get(ModelSettings, 1)
    if not settings.enabled or not model or settings.confirmed_base_url != model.base_url:
        raise MemoryConflict("请先确认模型地址并开启长期记忆。")
    return model.base_url, model.revision, settings.revision


@dataclass(frozen=True)
class Inputs:
    consent: tuple[str, str, int]
    turns: tuple[Turn, ...]
    records: tuple[MemoryRecord, ...]

    @property
    def ids(self):
        return [t.id for t in self.turns]

    async def verify(self, db):
        if self.consent != await _consent(db):
            raise MemoryConflict("模型或记忆开关已变化，请重新整理。")
        if self.turns:
            valid_convs = set(await db.scalars(
                select(ChatConversation.id).where(
                    ChatConversation.id.in_({t.conversation for t in self.turns}),
                    ChatConversation.confirmed_base_url == self.consent[0],
                )
            ))
            pending = set(await db.scalars(select(ChatTurn.id).where(
                ChatTurn.id.in_(self.ids), ChatTurn.dreamed_at.is_(None), ChatTurn.dream_allowed.is_not(False))))
            if valid_convs != {t.conversation for t in self.turns} or pending != set(self.ids):
                raise MemoryConflict("原会话或整理进度已变化，请重新整理。")


async def collect(sessions, options: Options):
    async with sessions() as db:
        consent = await _consent(db)
        records = tuple(await _records(db))
        turns = []
        after = 0
        while options.scope != "memories" and len(turns) < MAX_TURNS:
            allowed = (ChatTurn.dream_allowed.is_(True) if options.scope == "pending"
                       else ChatTurn.dream_allowed.is_not(False))
            rows = (await db.execute(
                select(ChatTurn.id, ChatTurn.conversation_id, ChatTurn.created_at,
                       ChatTurn.question, ChatTurn.answer)
                .join(ChatConversation, ChatConversation.id == ChatTurn.conversation_id)
                .where(
                    ChatTurn.dreamed_at.is_(None),
                    allowed,
                    ChatTurn.id > after,
                    ChatConversation.confirmed_base_url == consent[0],
                )
                .order_by(ChatTurn.id).limit(100)
            )).all()
            if not rows:
                break
            after = rows[-1].id
            for row in rows:
                if not eligible(row.question):
                    continue
                turns.append(Turn(row.id, row.conversation_id, row.created_at, row.question,
                                  row.answer[:600] if eligible(row.answer) else ""))
                if len(turns) == MAX_TURNS:
                    break
        return Inputs(consent, tuple(turns), records)


@dataclass
class Run:
    id: str = field(default_factory=lambda: token_hex(16))
    status: str = "running"
    message: str = ""
    inputs: Inputs | None = None
    total: int = 0
    completed: int = 0
    calls: int = 0
    tokens: int = 0
    missing_usage: int = 0
    evidence: dict[int, list[str]] = field(default_factory=dict)
    proposals: list = field(default_factory=list)


class Dreaming:
    """一个本机服务只保留一个任务。重启丢弃未确认结果，数据库中的轮次仍可重试。"""

    def __init__(self, sessions, pipeline):
        self.sessions = sessions
        self.pipeline = pipeline
        self.run = None
        self.task = None

    def start(self, options):
        if self.run and self.run.status in ("running", "review", "saving"):
            raise MemoryConflict("已有整理任务，请先完成或取消。")
        self.run = Run()
        self.task = asyncio.create_task(self._work(self.run, options))
        return self.run

    async def _work(self, run, options):
        try:
            run.inputs = await collect(self.sessions, options)
            if not run.inputs.turns and options.scope != "memories":
                run.status, run.message = "done", "没有符合条件的待整理对话。"
            else:
                run.proposals = await self.pipeline(self.sessions, run)
                async with self.sessions() as db:
                    await run.inputs.verify(db)
                run.status = "review"
        except asyncio.CancelledError:
            run.status = "cancelled"
            raise
        except MemoryConflict as exc:
            run.status, run.message = "failed", str(exc)
        except Exception as exc:
            logger.warning("Dreaming 执行失败: %s", type(exc).__name__)
            run.status, run.message = "failed", "整理失败，请检查模型服务或缩小范围后重试。进度未推进。"
        finally:
            if run.status != "review":
                run.inputs = None
                run.evidence.clear()
                run.proposals.clear()

    async def cancel(self):
        run = self.run
        if not run or run.status not in ("running", "review"):
            return
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        run.evidence.clear()
        run.status, run.inputs, run.proposals = "cancelled", None, []
