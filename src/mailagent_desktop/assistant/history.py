"""本地问答存储。只在回答成功后调用 save_turn，不持有跨网络请求的事务。"""
import json
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select

from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.storage.database import utc_now

from .models import ChatContextItem, ChatContextState, ChatConversation, ChatTurn, ModelSettings
from .settings import authorized_settings

HISTORY_BYTES = 64 * 1024
_BATCH = 32


class HistoryConflict(Exception):
    """会话已删除、上一轮已改变或请求编号被重复用于其他问题。"""


@dataclass(frozen=True)
class HistoryScope:
    revision: str


@dataclass(frozen=True)
class SavedTurn:
    id: int
    question: str
    answer: str
    request_id: str
    created_at: datetime | None = None


def _saved(t: ChatTurn) -> SavedTurn:
    return SavedTurn(t.id, t.question, t.answer, t.request_id, t.created_at)


async def _check(db, scope: HistoryScope, conversation: ChatConversation | None) -> str:
    settings = await db.scalar(authorized_settings())
    if not settings or settings.revision != scope.revision:
        raise PermissionError("模型配置已变化")
    if conversation and settings.base_url != conversation.confirmed_base_url:
        raise PermissionError("模型服务地址已变化")
    return settings.base_url


async def _conversation(db, scope: HistoryScope, conversation_id: str) -> ChatConversation:
    conversation = await db.get(ChatConversation, conversation_id)
    if conversation is None:
        raise HistoryConflict("会话已不存在")
    await _check(db, scope, conversation)
    return conversation


async def create_conversation(sessions, scope: HistoryScope) -> str:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        url = await _check(db, scope, None)
        key = secrets.token_hex(16)
        db.add(ChatConversation(id=key, title="新会话", confirmed_base_url=url))
    return key


async def save_turn(sessions, scope: HistoryScope, conversation_id: str, *, request_id: str,
                    expected_last_turn_id: int | None, question: str, answer: str,
                    dream_allowed: bool | None = None, context_write: dict | None = None) -> int:
    if not request_id.strip() or not question.strip() or not answer.strip():
        raise ValueError("只保存有请求编号的完整问答")
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        conversation = await _conversation(db, scope, conversation_id)
        same = ChatTurn.conversation_id == conversation_id
        existing = await db.scalar(select(ChatTurn).where(same, ChatTurn.request_id == request_id))
        if existing:
            if existing.question != question:
                raise HistoryConflict("该请求编号已用于其他问题")
            return existing.id
        latest = await db.scalar(select(ChatTurn.id).where(same).order_by(ChatTurn.id.desc()).limit(1))
        if latest != expected_last_turn_id:
            raise HistoryConflict("会话已更新，请重新加载")
        if latest is None:
            conversation.title = " ".join(question.split())[:40]
        conversation.updated_at = utc_now()
        turn = ChatTurn(conversation_id=conversation_id, request_id=request_id,
                        question=question, answer=answer, dream_allowed=dream_allowed)
        db.add(turn)
        await db.flush()
        if context_write is not None:
            from .context_manager import ContextManager
            await ContextManager.record_turn_in_tx(
                db, scope, conversation_id, turn_id=turn.id, **context_write
            )
        return turn.id


def history_pair(question: str, answer: str) -> list[dict[str, str]]:
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": json.dumps({"answer": answer}, ensure_ascii=False)},
    ]


def turn_bytes(question: str, answer: str) -> int:
    return sum(message_bytes(m) for m in history_pair(question, answer))


async def load_history(sessions, scope: HistoryScope, conversation_id: str, *,
                       request_id: str | None = None, expected_last_turn_id: int | None = None,
                       include_overflow: bool = False) -> list[SavedTurn]:
    """在同一快照从最近向前选取能完整放入预算的连续问答，最后按时间正序返回。"""
    async with sessions() as db:
        await _conversation(db, scope, conversation_id)
        same = ChatTurn.conversation_id == conversation_id
        query = select(ChatTurn).where(same).order_by(ChatTurn.id.desc()).limit(_BATCH)
        batch = list(await db.scalars(query))
        if request_id:
            last = batch[0] if batch else None
            if last and last.request_id == request_id:
                return [_saved(last)]
            if (last.id if last else None) != expected_last_turn_id:
                raise HistoryConflict("会话已更新，请重新加载")
            if await db.scalar(select(ChatTurn.id).where(same, ChatTurn.request_id == request_id)):
                raise HistoryConflict("该请求已完成，会话已有后续问答")

        remaining = HISTORY_BYTES
        kept = []
        while batch:
            for t in batch:
                saved = _saved(t)
                cost = turn_bytes(t.question, t.answer)
                if cost > remaining:
                    if include_overflow:
                        kept.append(saved)
                    return kept[::-1]
                kept.append(saved)
                remaining -= cost
            if len(batch) < _BATCH or (not remaining and not include_overflow):
                break
            batch = list(await db.scalars(query.where(ChatTurn.id < batch[-1].id)))
        return kept[::-1]


async def list_conversations(sessions):
    """只列出已完成过问答的会话，空白首问或中断的首问不占用历史列表。"""
    async with sessions() as db:
        latest = (select(ChatTurn.id).where(ChatTurn.conversation_id == ChatConversation.id)
                  .order_by(ChatTurn.id.desc()).limit(1).scalar_subquery())
        query = select(ChatConversation.id, ChatConversation.title, ChatConversation.updated_at,
                       latest.label("last_turn_id")).order_by(ChatConversation.updated_at.desc(),
                                                             ChatConversation.id.desc())
        return [dict(conversation_id=r.id, title=r.title, updated_at=r.updated_at.isoformat() + "Z",
                     last_turn_id=r.last_turn_id) for r in await db.execute(query) if r.last_turn_id]


async def conversation_page(sessions, key: str, before: int | None = None):
    """只读本地历史。展示分页独立于模型的历史字节预算。"""
    async with sessions() as db:
        conversation = await db.get(ChatConversation, key)
        if not conversation:
            return None
        settings = await db.get(ModelSettings, 1)
        if not settings:
            raise PermissionError
        await _check(db, HistoryScope(settings.revision), conversation)
        query = select(ChatTurn).where(ChatTurn.conversation_id == key)
        if before is not None:
            query = query.where(ChatTurn.id < before)
        turns = list(await db.scalars(query.order_by(ChatTurn.id.desc()).limit(11)))
        more = len(turns) > 10
        turns = turns[:10]
        ordered_turns = list(reversed(turns))
        turn_ids = [t.id for t in ordered_turns]
        grouped_items: dict[int, list[tuple]] = {tid: [] for tid in turn_ids}
        if turn_ids:
            ctx_rows = await db.execute(
                select(
                    ChatContextItem.turn_id,
                    ChatContextItem.role,
                    ChatContextItem.tool_name,
                    ChatContextItem.tool_call_id,
                    ChatContextItem.payload_json,
                )
                .where(
                    ChatContextItem.conversation_id == key,
                    ChatContextItem.turn_id.in_(turn_ids),
                )
                .order_by(ChatContextItem.seq)
            )
            for tid, role, tool_name, tool_call_id, payload_json in ctx_rows:
                if tid in grouped_items:
                    grouped_items[tid].append((role, tool_name, tool_call_id, payload_json))
        from .mcp_sources import extract_drafts_from_items, extract_sources_from_items
        items = [
            dict(
                id=t.id,
                question=t.question,
                answer=t.answer,
                history_bytes=turn_bytes(t.question, t.answer),
                sources=extract_sources_from_items(grouped_items[t.id]),
                drafts=extract_drafts_from_items(grouped_items[t.id]),
            )
            for t in ordered_turns
        ]
        ctx_state = await db.get(ChatContextState, key)
        has_summary = ctx_state is not None and ctx_state.anchor_json is not None
        return dict(conversation_id=key, turns=items, has_more=more,
                    has_summary=has_summary, history_budget=HISTORY_BYTES)


async def delete_conversation(sessions, key: str) -> None:
    async with sessions.begin() as db:
        await db.execute(delete(ChatConversation).where(ChatConversation.id == key))


async def clear_summary(sessions, key: str) -> None:
    async with sessions.begin() as db:
        from .context_manager import ContextManager
        ContextManager.reset_anchor_sync(await db.get(ChatContextState, key))
