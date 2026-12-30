"""瘦身版会话级 ContextManager：统一前缀装配、append-only 上下文流与粘性清理。"""
from dataclasses import dataclass, field
from datetime import UTC
import json

from sqlalchemy import func, select

from mailagent_desktop.agent.context import (
    CLEARED_PREFIX,
    EXCLUDE_TOOLS,
    _clear_payload,
    message_bytes,
    message_tokens,
    scrub_draft_content,
)
from mailagent_desktop.storage.database import utc_now

from .history import HistoryConflict, HistoryScope, _conversation
from .models import ChatContextItem, ChatContextState, ChatTurn
from .prompts import HISTORY_SYSTEM, MEMORY_SYSTEM, UNIFIED_CONTEXT_SYSTEM
from .summaries import COMPACT_TRIGGER_TOKENS, _message

# 关闭摘要时保留的近期对话上限（与摘要触发线统一使用 Token 口径）。
HISTORY_MAX_TOKENS = COMPACT_TRIGGER_TOKENS


@dataclass(frozen=True)
class LoadedContext:
    conversation_id: str
    generation: int
    anchor_seq: int
    anchor_through_turn_id: int | None
    anchor_message: dict | None
    messages: list[dict]
    item_seqs: list[int]
    sticky_indices: set[int] = field(default_factory=set)
    protected_indices: set[int] = field(default_factory=set)
    cleared_tool_ids: set[str] = field(default_factory=set)
    last_prompt_tokens: int | None = None
    has_summary: bool = False
    gap: bool = False
    staged_anchor_json: str | None = None
    staged_through_seq: int | None = None
    staged_through_turn_id: int | None = None
    staged_base_tokens: int | None = None


def build_static_system(base_system: str, catalog_prompt: str, extra_prompt: str = "", *,
                        multi_turn: bool = False) -> str:
    """仅拼接会话期间字节级不变的静态规则；禁止写入日期或开关文案。"""
    parts = [base_system, catalog_prompt, extra_prompt]
    if multi_turn:
        parts.extend([HISTORY_SYSTEM, MEMORY_SYSTEM, UNIFIED_CONTEXT_SYSTEM])
    return "".join(parts)


def build_turn_ephemeral(*, today: str,
                         memory_message: dict | None = None, memory_records: tuple = (),
                         has_prior_context: bool = False,
                         gap: bool = False, compact_enabled: bool = False,
                         extra_note: str = "") -> list[dict]:
    """构建仅追加在本轮 user 问题之前的动态尾块，绝不修改第 0 条 system 或历史前缀。"""
    notes = [f"本地日期为 {today}。"]
    if extra_note:
        notes.append(extra_note)
    if compact_enabled and gap:
        notes.append("部分较早历史未覆盖，不得猜测遗漏内容。")
    elif not compact_enabled:
        notes.append("本轮未启用较早对话摘要。")
    result: list[dict] = [{"role": "user", "name": "turn_context", "content": "\n".join(notes)}]
    if memory_message is not None:
        result.append(memory_message.copy())
        # 仅在已有历史或摘要时附更正提醒，避免新会话重复提醒最新值，且不修改历史中间位置。
        updated = (
            [{"id": r.id, "content": r.content} for r in memory_records if getattr(r, "revision", 1) >= 2]
            if has_prior_context else []
        )
        if updated:
            notice = {
                "role": "user", "name": "memory_correction",
                "content": "【长期记忆更正】当前确认值\n" + json.dumps(
                    updated, ensure_ascii=False, separators=(",", ":")),
            }
            if message_bytes(notice) > 2048:
                ids = [r["id"] for r in updated]
                notice["content"] = f"【长期记忆更正】请核对前置记忆中的最新值，id={ids}"
            result.append(notice)
    return result


def assemble_messages(*, static_system: str, anchor_message: dict | None = None,
                      history_messages: list[dict] = (), history_seqs: list[int] = (),
                      history_sticky: set[int] = (), history_protected: set[int] = (),
                      ephemeral: list[dict] = (), question_message: dict
                      ) -> tuple[list[dict], list[int | None], set[int], set[int]]:
    """单一声明式装配入口，保证 [静态前缀, 可选锚点, 历史流水, 动态尾块, 当前问题] 顺序固定。"""
    messages: list[dict] = [{"role": "system", "content": static_system}]
    item_seqs: list[int | None] = [None]
    if anchor_message is not None:
        messages.append(anchor_message)
        item_seqs.append(None)
    offset = len(messages)
    messages.extend(history_messages)
    item_seqs.extend(history_seqs)
    sticky_indices = {offset + i for i in history_sticky}
    protected_indices = {offset + i for i in history_protected}
    messages.extend(ephemeral)
    item_seqs.extend([None] * len(ephemeral))
    messages.append(question_message)
    item_seqs.append(None)
    return messages, item_seqs, sticky_indices, protected_indices


def _parse_json_list(raw: str | None) -> list:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def _group_ranges(items: list[ChatContextItem]) -> list[tuple[int, int]]:
    """将活跃流水按原子组切分，绝不劈开 assistant(tool_calls) 与紧随其后的 tool 结果。"""
    ranges: list[tuple[int, int]] = []
    i = 0
    total = len(items)
    while i < total:
        item = items[i]
        if item.role == "assistant":
            try:
                payload = json.loads(item.payload_json)
            except (ValueError, TypeError):
                payload = {}
            calls = payload.get("tool_calls") or []
            if calls:
                names = {c.get("id") for c in calls if isinstance(c, dict)}
                end = i + 1
                while end < total and items[end].role == "tool" and items[end].tool_call_id in names:
                    end += 1
                ranges.append((i, end))
                i = end
                continue
        ranges.append((i, i + 1))
        i += 1
    return ranges


def _tail_within_tokens(items: list[ChatContextItem], budget_tokens: int) -> list[ChatContextItem]:
    """关闭摘要时，从尾部按完整问答/工具组选取不超过 Token 预算的最近片段。"""
    groups = _group_ranges(items)
    kept_start = len(items)
    used = 0
    for start, end in reversed(groups):
        cost = 0
        for row in items[start:end]:
            try:
                cost += message_tokens(json.loads(row.payload_json))
            except (ValueError, TypeError):
                cost += (len(row.payload_json.encode("utf-8")) + 2) // 3
        if used + cost > budget_tokens:
            break
        used += cost
        kept_start = start
    while kept_start < len(items) and items[kept_start].role == "tool":
        kept_start += 1
    return items[kept_start:]


def _anchor_message(anchor_json: str | None) -> dict | None:
    if not anchor_json:
        return None
    try:
        return _message(anchor_json)
    except ValueError:
        return None


def _tag_turn_question(question: str, created_at) -> str:
    """回填旧 ChatTurn 时附带其当时本地日期标签，避免跨天会话时间错位。"""
    if created_at is None:
        return question
    dt = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    return f"[{dt.astimezone().date().isoformat()}] {question}"


class ContextManager:
    """会话级上下文状态管理器：负责回填、加载、粘性清理、追加落库与锚点重置。"""

    @staticmethod
    async def _backfill_if_missing(db, conversation_id: str) -> ChatContextState:
        state = await db.get(ChatContextState, conversation_id)
        if state is not None:
            max_ctx_turn_id = await db.scalar(
                select(func.max(ChatContextItem.turn_id)).where(
                    ChatContextItem.conversation_id == conversation_id
                )
            )
            unsynced = list(await db.scalars(
                select(ChatTurn).where(
                    ChatTurn.conversation_id == conversation_id,
                    ChatTurn.id > (max_ctx_turn_id or 0),
                ).order_by(ChatTurn.id)
            ))
            if unsynced:
                seq = await db.scalar(
                    select(func.max(ChatContextItem.seq)).where(
                        ChatContextItem.conversation_id == conversation_id
                    )
                ) or 0
                for turn in unsynced:
                    seq += 1
                    db.add(ChatContextItem(
                        conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="user",
                        payload_json=json.dumps(
                            {"role": "user", "content": _tag_turn_question(turn.question, turn.created_at)},
                            ensure_ascii=False,
                        ),
                    ))
                    seq += 1
                    db.add(ChatContextItem(
                        conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="assistant",
                        payload_json=json.dumps({"role": "assistant", "content": turn.answer}, ensure_ascii=False),
                    ))
                await db.flush()
            return state

        turns = list(await db.scalars(
            select(ChatTurn).where(ChatTurn.conversation_id == conversation_id).order_by(ChatTurn.id)
        ))
        seq = 0
        for turn in turns:
            seq += 1
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="user",
                payload_json=json.dumps(
                    {"role": "user", "content": _tag_turn_question(turn.question, turn.created_at)},
                    ensure_ascii=False,
                ),
            ))
            seq += 1
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="assistant",
                payload_json=json.dumps({"role": "assistant", "content": turn.answer}, ensure_ascii=False),
            ))

        state = ChatContextState(
            conversation_id=conversation_id, generation=0,
            anchor_seq=0, anchor_through_turn_id=None,
            anchor_json=None, last_prompt_tokens=None,
            cleared_tool_ids_json="[]", updated_at=utc_now(),
        )
        db.add(state)
        await db.flush()
        return state

    @staticmethod
    async def load(sessions, scope, conversation_id: str, *, compact: bool,
                   expected_last_turn_id: int | None, request_id: str | None = None) -> LoadedContext:
        access = HistoryScope(scope.revision)
        async with sessions.begin() as db:
            await db.connection(execution_options={"immediate": True})
            await _conversation(db, access, conversation_id)
            if request_id is not None:
                last_turn = await db.scalar(
                    select(ChatTurn.id).where(ChatTurn.conversation_id == conversation_id)
                    .order_by(ChatTurn.id.desc()).limit(1)
                )
                if last_turn != expected_last_turn_id:
                    raise HistoryConflict("会话已更新，请重新加载")

            state = await ContextManager._backfill_if_missing(db, conversation_id)
            cleared_tool_ids = set(_parse_json_list(state.cleared_tool_ids_json))

            min_seq = state.anchor_seq if (compact and state.anchor_json) else 0
            items = list(await db.scalars(
                select(ChatContextItem).where(
                    ChatContextItem.conversation_id == conversation_id,
                    ChatContextItem.seq > min_seq,
                ).order_by(ChatContextItem.seq)
            ))

            if not compact:
                items = _tail_within_tokens(items, HISTORY_MAX_TOKENS)

            # 保护包含 load_skill 的 assistant 批次不被清理。
            messages: list[dict] = []
            item_seqs: list[int] = []
            sticky_indices: set[int] = set()
            protected_indices: set[int] = set()
            last_assistant_idx: int | None = None
            for item in items:
                try:
                    payload = json.loads(item.payload_json)
                except (ValueError, TypeError):
                    continue
                if item.role == "assistant" and payload.get("tool_calls"):
                    last_assistant_idx = len(messages)
                if item.role == "tool":
                    if item.is_cleared:
                        # 数据库保留原始工具返回，仅在装填给大模型时做逻辑 [cleared] 占位。
                        short = _clear_payload(item.tool_name, payload.get("content"))
                        if short is not None:
                            payload["content"] = short
                        sticky_indices.add(len(messages))
                    if item.tool_name in EXCLUDE_TOOLS and last_assistant_idx is not None:
                        protected_indices.add(last_assistant_idx)
                messages.append(payload)
                item_seqs.append(item.seq)

            anchor_msg = _anchor_message(state.anchor_json) if compact else None
            return LoadedContext(
                conversation_id=conversation_id,
                generation=state.generation,
                anchor_seq=state.anchor_seq,
                anchor_through_turn_id=state.anchor_through_turn_id,
                anchor_message=anchor_msg,
                messages=messages,
                item_seqs=item_seqs,
                sticky_indices=sticky_indices,
                protected_indices=protected_indices,
                cleared_tool_ids=cleared_tool_ids,
                last_prompt_tokens=state.last_prompt_tokens,
                has_summary=anchor_msg is not None,
                staged_anchor_json=state.staged_anchor_json,
                staged_through_seq=state.staged_through_seq,
                staged_through_turn_id=state.staged_through_turn_id,
                staged_base_tokens=state.staged_base_tokens,
            )

    @staticmethod
    async def record_turn_in_tx(db, scope, conversation_id: str, *, turn_id: int,
                                expected_generation: int, question_text: str, turn_items: list[dict],
                                cleared_seqs: set[int] = (), cleared_tool_ids: set[str] = (),
                                last_prompt_tokens: int | None = None) -> None:
        """在调用方已开启的写事务内原子落库上下文流水与粘性清理擦除。"""
        state = await db.get(ChatContextState, conversation_id)
        if state is None:
            state = await ContextManager._backfill_if_missing(db, conversation_id)
        if state.generation != expected_generation:
            raise HistoryConflict("会话上下文版本已变化，请重新加载")

        persisted_cleared = set(_parse_json_list(state.cleared_tool_ids_json))

        # 1. 对本轮触发清理的历史消息，物理擦除数据库中的旧正文，保持粘性一致。
        if cleared_seqs:
            old_items = list(await db.scalars(
                select(ChatContextItem).where(
                    ChatContextItem.conversation_id == conversation_id,
                    ChatContextItem.seq.in_(sorted(cleared_seqs)),
                )
            ))
            for row in old_items:
                if row.role != "tool" or row.is_cleared:
                    continue
                try:
                    payload = json.loads(row.payload_json)
                except (ValueError, TypeError):
                    continue
                short = _clear_payload(row.tool_name, payload.get("content"))
                if short is not None:
                    row.is_cleared = True
                    if row.tool_call_id:
                        persisted_cleared.add(row.tool_call_id)

        persisted_cleared.update(cleared_tool_ids)

        # 2. 追加本轮完整消息流水（user -> assistant/tool_calls -> tool -> assistant）。
        max_seq = await db.scalar(
            select(func.max(ChatContextItem.seq)).where(
                ChatContextItem.conversation_id == conversation_id
            )
        ) or 0
        seq = max_seq + 1
        db.add(ChatContextItem(
            conversation_id=conversation_id, seq=seq, turn_id=turn_id, role="user",
            payload_json=json.dumps({"role": "user", "content": question_text}, ensure_ascii=False),
        ))
        for entry in turn_items:
            seq += 1
            payload = dict(entry["payload"])
            role = entry["role"]
            tool_name = entry.get("tool_name")
            tool_call_id = entry.get("tool_call_id")
            is_cleared = bool(entry.get("is_cleared", False))
            if role == "tool":
                raw_content = payload.get("content", "")
                scrubbed = scrub_draft_content(tool_name, raw_content)
                if scrubbed != raw_content:
                    payload["content"] = scrubbed
                    is_cleared = True
                if isinstance(payload.get("content"), str) and payload["content"].startswith(CLEARED_PREFIX):
                    is_cleared = True
                if is_cleared and tool_call_id:
                    persisted_cleared.add(tool_call_id)
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn_id,
                role=role,
                payload_json=json.dumps(payload, ensure_ascii=False),
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                is_cleared=is_cleared,
            ))

        state.cleared_tool_ids_json = json.dumps(sorted(persisted_cleared))
        if last_prompt_tokens is not None and last_prompt_tokens >= 0:
            state.last_prompt_tokens = last_prompt_tokens
        state.updated_at = utc_now()

    @staticmethod
    async def record_turn(sessions, scope, conversation_id: str, **kwargs) -> None:
        access = HistoryScope(scope.revision)
        async with sessions.begin() as db:
            await db.connection(execution_options={"immediate": True})
            await _conversation(db, access, conversation_id)
            await ContextManager.record_turn_in_tx(db, scope, conversation_id, **kwargs)

    @staticmethod
    def reset_anchor_sync(state: ChatContextState | None) -> None:
        if state is None:
            return
        state.anchor_seq = 0
        state.anchor_through_turn_id = None
        state.anchor_json = None
        state.staged_anchor_json = None
        state.staged_through_seq = None
        state.staged_through_turn_id = None
        state.staged_base_tokens = None
        state.generation += 1
        state.updated_at = utc_now()
