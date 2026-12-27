"""本地问答存储。只在回答成功后调用 save_turn，不持有跨网络请求的事务。"""
import json
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select

from mailagent_desktop.agent.context import message_bytes
from mailagent_desktop.emails.models import EmailDraft
from mailagent_desktop.emails.repository import source_rows
from mailagent_desktop.storage.database import utc_now

from .citations import citation_groups, encode_offsets, restore_parts
from .models import (
    ChatContextState,
    ChatConversation,
    ChatConversationAccount,
    ChatTurn,
    ChatTurnDraft,
    ChatTurnSource,
    ModelSettings,
)
from .settings import authorized_settings
from .tools import MailSource, REF_PLACEHOLDER

HISTORY_BYTES = 64 * 1024
_BATCH = 32


class HistoryConflict(Exception):
    """会话已删除、上一轮已改变或请求编号被重复用于其他问题。"""


@dataclass(frozen=True)
class HistoryScope:
    account_ids: frozenset[int]
    revision: str


@dataclass(frozen=True)
class SavedTurn:
    id: int
    question: str
    answer: str
    request_id: str
    sources: tuple[MailSource | None, ...]  # 失效原信占位，保持序号
    created_at: datetime | None = None
    parts: list[str | int] | None = None
    drafts: tuple[tuple[int, str], ...] = ()


def draft_fields(drafts):
    if not drafts:
        return {}
    result = {"drafts": [{"ordinal": n, "draft_id": key} for n, key in drafts]}
    if len(drafts) == 1:
        result["draft_id"] = drafts[0][1]
    return result


def _saved(t, sources):
    return SavedTurn(t.id, t.question, t.answer, t.request_id, tuple(sources), t.created_at,
                     restore_parts(t.answer, t.citation_offsets, len(sources)),
                     tuple((link.ordinal, link.draft_id) for link in t.drafts))


async def _check(db, scope, conversation):
    if not scope.account_ids:
        raise PermissionError("请选择已授权的邮箱")
    settings = await db.scalar(authorized_settings(scope.account_ids))
    if not settings or settings.revision != scope.revision:
        raise PermissionError("邮箱授权或模型配置已变化")
    if conversation:
        ids = await db.scalars(select(ChatConversationAccount.account_id).where(
            ChatConversationAccount.conversation_id == conversation.id))
        if frozenset(ids) != scope.account_ids or settings.base_url != conversation.confirmed_base_url:
            raise PermissionError("会话范围或模型服务地址已变化")
    return settings.base_url


async def _conversation(db, scope, conversation_id):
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
        await db.flush()
        db.add_all(ChatConversationAccount(conversation_id=key, account_id=i)
                   for i in scope.account_ids)
    return key


async def save_turn(sessions, scope: HistoryScope, conversation_id: str, *, request_id: str,
                    expected_last_turn_id: int | None, question: str, answer: str,
                    sources: tuple[MailSource, ...] = (), parts=None, drafts=(),
                    dream_allowed: bool | None = None, context_write: dict | None = None) -> int:
    """sources 仅接收按最终展示顺序排列的来源，不能使用全部搜索结果代替。"""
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
        for ordinal, draft_id in drafts:
            owner = await db.scalar(select(EmailDraft.email_account_id).where(EmailDraft.id == draft_id))
            if owner not in scope.account_ids:
                raise HistoryConflict("草稿已删除或已不属于当前会话，请刷新草稿箱。")
            db.add(ChatTurnDraft(turn_id=turn.id, draft_id=draft_id, ordinal=ordinal))

        ordered = list(dict.fromkeys(sources))
        turn.citation_offsets = encode_offsets(answer, parts, len(ordered))
        if any(src.account_id not in scope.account_ids for src in ordered):
            raise PermissionError("来源不属于本次会话")
        rows = await source_rows(db, [src.email_id for src in ordered])
        for ordinal, src in enumerate(ordered, 1):
            row = rows.get(src.email_id)
            if (not row or (src.ref and row.ref != src.ref)
                    or (row.email_account_id, row.uid_validity) != (src.account_id, src.uid_validity)):
                raise HistoryConflict("来源已失效，请重新检索")
            db.add(ChatTurnSource(turn_id=turn.id, ordinal=ordinal, account_id=src.account_id,
                                  email_id=src.email_id, uid_validity=src.uid_validity, uid=row.uid))
        if context_write is not None:
            from .context_manager import ContextManager
            await ContextManager.record_turn_in_tx(
                db, scope, conversation_id, turn_id=turn.id, **context_write
            )
        return turn.id


def history_pair(question, answer, cards, parts=None, drafts=None):
    payload = {"answer": answer, "cards": cards}
    if drafts:
        payload["drafts"] = drafts
    if groups := citation_groups(parts):
        payload["groups"] = groups
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": json.dumps(
            payload, ensure_ascii=False)},
    ]


def turn_bytes(question, answer, sources, parts=None, drafts=()):
    # 引用是定长 ASCII。用等长占位符计费，不登记预算外的邮件。
    cards = [REF_PLACEHOLDER if src is not None else None for src in sources]
    refs = {ordinal: "D" + "0" * 16 for ordinal, _ in drafts}
    return sum(message_bytes(m) for m in history_pair(question, answer, cards, parts, refs))


async def load_history(sessions, scope: HistoryScope, conversation_id: str, *,
                       request_id: str | None = None, expected_last_turn_id: int | None = None, include_overflow: bool = False):
    """在同一快照从最近向前选取能完整放入预算的连续问答，最后按时间正序返回。"""
    async with sessions() as db:
        await _conversation(db, scope, conversation_id)
        same = ChatTurn.conversation_id == conversation_id
        query = select(ChatTurn).where(same).order_by(ChatTurn.id.desc()).limit(_BATCH)
        batch = list(await db.scalars(query))
        if request_id:
            last = batch[0] if batch else None
            # 版本检查和重试基于数据库最后一轮，即使单轮过大无法发送给模型。
            if last and last.request_id == request_id:
                refs, _ = await _verified_sources(db, [last], scope.account_ids)
                return [_saved(last, refs[last.id])]
            if (last.id if last else None) != expected_last_turn_id:
                raise HistoryConflict("会话已更新，请重新加载")
            if await db.scalar(select(ChatTurn.id).where(same, ChatTurn.request_id == request_id)):
                raise HistoryConflict("该请求已完成，会话已有后续问答")

        remaining = HISTORY_BYTES
        kept = []
        while batch:
            refs, _ = await _verified_sources(db, batch, scope.account_ids)
            for t in batch:
                saved = _saved(t, refs[t.id])
                cost = turn_bytes(t.question, t.answer, saved.sources, saved.parts, saved.drafts)
                if cost > remaining:
                    # 切分时多保留一轮，区分恰好装满和仍有更早问答。
                    if include_overflow:
                        kept.append(saved)
                    return kept[::-1]
                kept.append(saved)
                remaining -= cost
            if len(batch) < _BATCH or (not remaining and not include_overflow):
                break
            batch = list(await db.scalars(query.where(ChatTurn.id < batch[-1].id)))
        return kept[::-1]


async def _verified_sources(db, turns, account_ids):
    """页面和模型共用原信校验。失效位置保留 None，避免后面的序号前移。"""
    refs = {turn.id: [] for turn in turns}
    saved = await db.scalars(select(ChatTurnSource).where(
        ChatTurnSource.turn_id.in_(refs)).order_by(ChatTurnSource.turn_id, ChatTurnSource.ordinal))
    sources = list(saved)
    rows = await source_rows(db, list({src.email_id for src in sources}))
    for src in sources:
        row = rows.get(src.email_id)
        valid = (row and src.account_id in account_ids and
                 (row.email_account_id, row.uid_validity, row.uid) ==
                 (src.account_id, src.uid_validity, src.uid))
        while len(refs[src.turn_id]) < src.ordinal - 1:
            refs[src.turn_id].append(None)
        refs[src.turn_id].append(MailSource(src.account_id, src.email_id, src.uid_validity, row.ref)
                                 if valid else None)
    return refs, rows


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


async def conversation_page(sessions, key, before=None):
    """只读本地历史。展示分页独立于模型的历史字节预算。"""
    async with sessions() as db:
        conversation = await db.get(ChatConversation, key)
        if not conversation:
            return None
        accounts = list(await db.scalars(select(ChatConversationAccount.account_id).where(
            ChatConversationAccount.conversation_id == key).order_by(ChatConversationAccount.account_id)))
        settings = await db.get(ModelSettings, 1)
        if not settings:
            raise PermissionError
        await _check(db, HistoryScope(frozenset(accounts), settings.revision), conversation)
        query = select(ChatTurn).where(ChatTurn.conversation_id == key)
        if before is not None:
            query = query.where(ChatTurn.id < before)
        turns = list(await db.scalars(query.order_by(ChatTurn.id.desc()).limit(11)))
        more = len(turns) > 10
        turns = turns[:10]
        refs, rows = await _verified_sources(db, turns, accounts)
        items = []
        for t in reversed(turns):
            saved = _saved(t, refs[t.id])
            item = dict(id=t.id, question=t.question, answer=t.answer,
                        history_bytes=turn_bytes(t.question, t.answer, saved.sources, saved.parts, saved.drafts),
                        cards=[source_card(rows[s.email_id]) if s else None for s in saved.sources])
            item.update(draft_fields(saved.drafts))
            if saved.parts is not None:
                item["parts"] = saved.parts
            items.append(item)
        ctx_state = await db.get(ChatContextState, key)
        has_summary = ctx_state is not None and ctx_state.anchor_json is not None
        return dict(conversation_id=key, account_ids=accounts, turns=items, has_more=more,
                    has_summary=has_summary, history_budget=HISTORY_BYTES)


def source_card(row):
    return dict(id=row.id, email_account_id=row.email_account_id,
                subject=(row.subject or "（无主题）")[:300], sender=(row.sender or "")[:160])


async def delete_conversation(sessions, key):
    async with sessions.begin() as db:
        # 外键级联只涉及会话范围、轮次和来源，邮件独立保留。
        await db.execute(delete(ChatConversation).where(ChatConversation.id == key))


async def pinned_source(sessions, access, key, card):
    """按用户点选的真实历史位置复核原信，不依赖当前上下文或模型猜出的编号。"""
    sources = await turn_sources(sessions, access, key, card.turn_id)
    if card.ordinal <= len(sources) and sources[card.ordinal - 1]:
        return sources[card.ordinal - 1]
    raise HistoryConflict("所选原信已失效，请重新选择")


async def turn_sources(sessions, access, key, turn_id):
    async with sessions() as db:
        await _conversation(db, access, key)
        turn = await db.scalar(select(ChatTurn).where(
            ChatTurn.conversation_id == key, ChatTurn.id == turn_id))
        if turn:
            refs, _ = await _verified_sources(db, [turn], access.account_ids)
            return refs[turn.id]
    raise HistoryConflict("所选原信已失效，请重新选择")


async def clear_summary(sessions, key):
    async with sessions.begin() as db:
        from .context_manager import ContextManager
        ContextManager.reset_anchor_sync(await db.get(ChatContextState, key))
