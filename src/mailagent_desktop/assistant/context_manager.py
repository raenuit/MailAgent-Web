"""瘦身版会话级 ContextManager：统一前缀装配、append-only 上下文流、粘性清理/撤权擦除、会话级 cite。"""
from dataclasses import dataclass, field
from datetime import UTC
import json

from sqlalchemy import func, select

from mailagent_desktop.agent.context import (
    CLEARED_PREFIX,
    CLEARED_REVOKED,
    EXCLUDE_TOOLS,
    _clear_payload,
    message_bytes,
    message_tokens,
    scrub_draft_content,
)
from mailagent_desktop.emails.repository import source_rows
from mailagent_desktop.storage.database import utc_now

from .history import HistoryConflict, HistoryScope, _conversation
from .models import ChatContextItem, ChatContextSource, ChatContextState, ChatTurn, ChatTurnSource
from .prompts import HISTORY_SYSTEM, INLINE_SYSTEM, MAIL_SYSTEM, MEMORY_SYSTEM, UNIFIED_CONTEXT_SYSTEM
from .summaries import COMPACT_TRIGGER_TOKENS, SUMMARY_LABEL, _message
from .tools import MailSource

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
    next_cite: int = 1
    known_cites: dict[tuple[int, int, int], int] = field(default_factory=dict)
    active_sources: list[tuple[int, MailSource]] = field(default_factory=list)
    readable_sources: list[MailSource] = field(default_factory=list)
    last_prompt_tokens: int | None = None
    has_summary: bool = False
    gap: bool = False
    staged_anchor_json: str | None = None
    staged_through_seq: int | None = None
    staged_through_turn_id: int | None = None
    staged_base_tokens: int | None = None


def build_static_system(base_system: str, catalog_prompt: str, citation_prompt: str, *,
                        multi_turn: bool = False, writing_mode: bool = False) -> str:
    """仅拼接会话期间字节级不变的静态规则；禁止写入日期、草稿清单、点选状态或开关文案。"""
    parts = [base_system, catalog_prompt, citation_prompt]
    if multi_turn and not writing_mode:
        parts.extend([HISTORY_SYSTEM, MEMORY_SYSTEM, UNIFIED_CONTEXT_SYSTEM])
    return "".join(parts)


def build_turn_ephemeral(*, today: str, drafts_note: str = "",
                         memory_message: dict | None = None, memory_records: tuple = (),
                         has_prior_context: bool = False, multi_turn: bool = False,
                         pinned_draft_ref: str | None = None, pinned_mail_ref: str | None = None,
                         gap: bool = False, compact_enabled: bool = False,
                         writing_mode: str | None = None, extra_note: str = "") -> list[dict]:
    """构建仅追加在本轮 user 问题之前的动态尾块，绝不修改第 0 条 system 或历史前缀。"""
    notes = [f"本地日期为 {today}。"]
    if drafts_note:
        notes.append(drafts_note)
    # 多轮模式已在固定 HISTORY_SYSTEM 中定义 pinned_draft / pinned_mail，避免重复提示。
    if not multi_turn:
        if pinned_draft_ref:
            notes.append("pinned_draft 是用户点选的参考草稿引用。")
        if pinned_mail_ref:
            notes.append("pinned_mail 是用户点选的参考原信引用。")
    if writing_mode:
        notes.append(f"本次用户选择的写作方式为 {writing_mode}。")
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
    if pinned_draft_ref:
        result.append({"role": "user", "name": "pinned_draft", "content": pinned_draft_ref})
    if pinned_mail_ref:
        result.append({"role": "user", "name": "pinned_mail", "content": pinned_mail_ref})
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
    # 确保起始处不落在孤立的 tool 消息或没有 user 的中间位置。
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
    """会话级上下文状态管理器：负责回填、加载、撤权擦除、追加落库与锚点重置。"""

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
        # 从旧 ChatTurn / ChatTurnSource 平滑回填，不丢失历史会话。
        from .citations import restore_parts

        turns = list(await db.scalars(
            select(ChatTurn).where(ChatTurn.conversation_id == conversation_id).order_by(ChatTurn.id)
        ))
        next_cite = 1
        email_to_cite: dict[tuple[int, int, int], int] = {}
        turn_sources_map: dict[int, list[ChatTurnSource]] = {}
        if turns:
            turn_ids = [t.id for t in turns]
            sources = list(await db.scalars(
                select(ChatTurnSource).where(ChatTurnSource.turn_id.in_(turn_ids))
                .order_by(ChatTurnSource.turn_id, ChatTurnSource.ordinal)
            ))
            for src in sources:
                turn_sources_map.setdefault(src.turn_id, []).append(src)
                key = (src.email_id, src.uid_validity, src.uid)
                if key not in email_to_cite:
                    email_to_cite[key] = next_cite
                    db.add(ChatContextSource(
                        conversation_id=conversation_id, cite=next_cite,
                        account_id=src.account_id, email_id=src.email_id,
                        uid_validity=src.uid_validity, uid=src.uid,
                    ))
                    next_cite += 1

        # 预查历史来源对应的稳定 ref，方便离线或真实模型沿用回填的引用编号。
        all_src_ids = [s.email_id for group in turn_sources_map.values() for s in group]
        src_rows = await source_rows(db, all_src_ids) if all_src_ids else {}

        seq = 0
        turn_last_seq: dict[int, int] = {}
        for turn in turns:
            seq += 1
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="user",
                payload_json=json.dumps(
                    {"role": "user", "content": _tag_turn_question(turn.question, turn.created_at)},
                    ensure_ascii=False,
                ),
            ))
            t_sources = turn_sources_map.get(turn.id, [])
            answer_text = turn.answer
            ordinal_to_cite = {}
            for src in t_sources:
                ordinal_to_cite[src.ordinal] = email_to_cite[(src.email_id, src.uid_validity, src.uid)]
            if t_sources:
                parts = restore_parts(turn.answer, turn.citation_offsets, max(ordinal_to_cite))
                if parts is not None:
                    answer_text = "".join(
                        part if isinstance(part, str) else (
                            f"[[{ordinal_to_cite[part]}]]" if part in ordinal_to_cite else ""
                        )
                        for part in parts
                    )
                else:
                    # 旧版无内嵌偏移时，附带紧凑的引用对应关系，避免历史追问失焦。
                    refs_note = " ".join(f"#{n}:[[{c}]]" for n, c in sorted(ordinal_to_cite.items()))
                    answer_text = f"{turn.answer}\n（历史原信：{refs_note}）"
                # 补一条已清理的只读定位 tool 记录以关联 cite -> ref，顺序保持 user -> tool_call -> tool -> assistant。
                valid_eids = []
                ref_items = []
                for src in t_sources:
                    row = src_rows.get(src.email_id)
                    if row and row.ref and (row.email_account_id, row.uid_validity, row.uid) == (
                        src.account_id, src.uid_validity, src.uid
                    ):
                        cite = email_to_cite[(src.email_id, src.uid_validity, src.uid)]
                        ref_items.append({"cite": cite, "ref": row.ref})
                        valid_eids.append(src.email_id)
                if ref_items:
                    call_id = f"legacy_{turn.id}"
                    seq += 1
                    db.add(ChatContextItem(
                        conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="assistant",
                        payload_json=json.dumps({
                            "role": "assistant",
                            "tool_calls": [{"id": call_id, "type": "function",
                                            "function": {"name": "search_mail", "arguments": "{}"}}],
                        }, ensure_ascii=False),
                    ))
                    seq += 1
                    db.add(ChatContextItem(
                        conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="tool",
                        tool_call_id=call_id, tool_name="search_mail",
                        source_email_ids_json=json.dumps(sorted(set(valid_eids))),
                        payload_json=json.dumps({
                            "role": "tool", "tool_call_id": call_id,
                            "content": json.dumps({"items": ref_items, "context_notice": "[cleared] 旧会话回填定位索引。"},
                                                  ensure_ascii=False, separators=(",", ":")),
                        }, ensure_ascii=False),
                        is_cleared=True,
                    ))
            seq += 1
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn.id, role="assistant",
                payload_json=json.dumps({"role": "assistant", "content": answer_text}, ensure_ascii=False),
            ))
            turn_last_seq[turn.id] = seq

        state = ChatContextState(
            conversation_id=conversation_id, generation=0,
            anchor_seq=0, anchor_through_turn_id=None,
            anchor_json=None, next_cite=next_cite,
            last_prompt_tokens=None, cleared_tool_ids_json="[]", updated_at=utc_now(),
        )
        db.add(state)
        await db.flush()
        return state

    @staticmethod
    async def load(sessions, scope, conversation_id: str, *, compact: bool,
                   expected_last_turn_id: int | None, request_id: str | None = None) -> LoadedContext:
        access = HistoryScope(scope.account_ids, scope.revision)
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

            # 收集需要核验的邮件 ID（活跃未清理 tool 结果 + 会话 cite 映射表）。
            source_rows_map_ids: set[int] = set()
            for item in items:
                if item.role == "tool" and not item.is_cleared:
                    for eid in _parse_json_list(item.source_email_ids_json):
                        if type(eid) is int:
                            source_rows_map_ids.add(eid)
            ctx_sources = list(await db.scalars(
                select(ChatContextSource).where(ChatContextSource.conversation_id == conversation_id)
                .order_by(ChatContextSource.cite)
            ))
            for src in ctx_sources:
                source_rows_map_ids.add(src.email_id)

            db_rows = await source_rows(db, list(source_rows_map_ids)) if source_rows_map_ids else {}

            def _is_valid_email(eid: int, account_id: int | None = None,
                                uid_validity: int | None = None, uid: int | None = None) -> bool:
                row = db_rows.get(eid)
                if not row or row.email_account_id not in scope.account_ids or not row.ref:
                    return False
                if account_id is not None and row.email_account_id != account_id:
                    return False
                if uid_validity is not None and row.uid_validity != uid_validity:
                    return False
                if uid is not None and row.uid != uid:
                    return False
                return True

            # 建立有效邮件身份 -> cite，并找出仍留在未清理活跃上下文中的 email_id。
            known_cites: dict[tuple[int, int, int], int] = {}
            valid_source_by_email: dict[int, tuple[int, MailSource]] = {}
            for src in ctx_sources:
                if _is_valid_email(src.email_id, src.account_id, src.uid_validity, src.uid):
                    row = db_rows[src.email_id]
                    known_cites[(src.account_id, src.email_id, src.uid_validity)] = src.cite
                    valid_source_by_email[src.email_id] = (
                        src.cite, MailSource(src.account_id, src.email_id, src.uid_validity, row.ref)
                    )

            # 撤权 / 删信联动：只要某条未清理 tool 结果涉及已失效或撤权邮件，立即物理擦除正文。
            state_dirty = False
            active_email_ids: set[int] = set()
            for item in items:
                if item.role != "tool" or item.is_cleared:
                    continue
                eids = [eid for eid in _parse_json_list(item.source_email_ids_json) if type(eid) is int]
                if not eids:
                    continue
                invalid = False
                for eid in eids:
                    # 必须仍存在于授权范围且身份未变（若登记在 ctx_sources 中则校验 uid/uid_validity）。
                    if eid in valid_source_by_email:
                        continue
                    matching_src = next((s for s in ctx_sources if s.email_id == eid), None)
                    if matching_src is not None:
                        invalid = True
                        break
                    if not _is_valid_email(eid):
                        invalid = True
                        break
                if invalid:
                    try:
                        payload = json.loads(item.payload_json)
                    except (ValueError, TypeError):
                        payload = {"role": "tool", "tool_call_id": item.tool_call_id or "", "content": ""}
                    payload["content"] = CLEARED_REVOKED
                    item.payload_json = json.dumps(payload, ensure_ascii=False)
                    item.is_cleared = True
                    if item.tool_call_id:
                        cleared_tool_ids.add(item.tool_call_id)
                    state_dirty = True
                else:
                    active_email_ids.update(eids)

            if state_dirty:
                state.cleared_tool_ids_json = json.dumps(sorted(cleared_tool_ids))
                state.updated_at = utc_now()

            # 关闭摘要时仅保留能放进 HISTORY_MAX_TOKENS 的尾部完整原子组。
            if not compact:
                items = _tail_within_tokens(items, HISTORY_MAX_TOKENS)

            # 保护包含 load_skill 的 assistant 批次不被清理。
            messages: list[dict] = []
            item_seqs: list[int] = []
            sticky_indices: set[int] = set()
            protected_indices: set[int] = set()
            last_assistant_idx: int | None = None
            for idx, item in enumerate(items):
                try:
                    payload = json.loads(item.payload_json)
                except (ValueError, TypeError):
                    continue
                if item.role == "assistant" and payload.get("tool_calls"):
                    last_assistant_idx = len(messages)
                if item.role == "tool":
                    if item.is_cleared:
                        sticky_indices.add(len(messages))
                    if item.tool_name in EXCLUDE_TOOLS and last_assistant_idx is not None:
                        protected_indices.add(last_assistant_idx)
                messages.append(payload)
                item_seqs.append(item.seq)

            anchor_msg = _anchor_message(state.anchor_json) if compact else None
            active_sources = [
                valid_source_by_email[eid]
                for eid in sorted(active_email_ids)
                if eid in valid_source_by_email
            ]
            readable_sources = [
                src for _, (_, src) in sorted(valid_source_by_email.items())
            ]
            # 若未开启摘要但存在旧锚点，仅保留最近片段而不注入摘要。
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
                next_cite=state.next_cite,
                known_cites=known_cites,
                active_sources=active_sources,
                readable_sources=readable_sources,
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
                                last_prompt_tokens: int | None = None,
                                new_citations: list[tuple[int, MailSource]] = (),
                                next_cite: int | None = None) -> None:
        """在调用方已开启的写事务内原子落库上下文流水、清理擦除与 cite 映射。"""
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
                    payload["content"] = short
                    row.payload_json = json.dumps(payload, ensure_ascii=False)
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
            eids = entry.get("source_email_ids") or []
            db.add(ChatContextItem(
                conversation_id=conversation_id, seq=seq, turn_id=turn_id,
                role=role,
                payload_json=json.dumps(payload, ensure_ascii=False),
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                source_email_ids_json=json.dumps(eids) if eids else None,
                is_cleared=is_cleared,
            ))

        # 3. 写入本轮新增的会话级 cite 映射，防止重复邮件键冲突。
        if new_citations:
            rows = await source_rows(db, [src.email_id for _, src in new_citations])
            existing_mails = set((await db.execute(
                select(ChatContextSource.email_id, ChatContextSource.uid_validity, ChatContextSource.uid).where(
                    ChatContextSource.conversation_id == conversation_id,
                    ChatContextSource.email_id.in_(list(rows)),
                )
            )).all()) if rows else set()
            for cite, src in new_citations:
                row = rows.get(src.email_id)
                if (not row or (row.email_account_id, row.uid_validity) != (src.account_id, src.uid_validity)):
                    continue
                if (src.email_id, src.uid_validity, row.uid) in existing_mails:
                    continue
                if await db.get(ChatContextSource, (conversation_id, cite)) is None:
                    db.add(ChatContextSource(
                        conversation_id=conversation_id, cite=cite,
                        account_id=src.account_id, email_id=src.email_id,
                        uid_validity=src.uid_validity, uid=row.uid,
                    ))
                    existing_mails.add((src.email_id, src.uid_validity, row.uid))

        state.cleared_tool_ids_json = json.dumps(sorted(persisted_cleared))
        if next_cite is not None and next_cite > state.next_cite:
            state.next_cite = next_cite
        if last_prompt_tokens is not None and last_prompt_tokens >= 0:
            state.last_prompt_tokens = last_prompt_tokens
        state.updated_at = utc_now()

    @staticmethod
    async def record_turn(sessions, scope, conversation_id: str, **kwargs) -> None:
        access = HistoryScope(scope.account_ids, scope.revision)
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
