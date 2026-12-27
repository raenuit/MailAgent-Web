"""每次追问都复核会话，仅登记本轮复核通过的邮件引用。"""

from pydantic import BaseModel, ConfigDict, Field

from .history import HistoryConflict, HistoryScope, load_history, pinned_source, save_turn


class Card(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    turn_id: int = Field(gt=0, lt=2**63)
    ordinal: int = Field(gt=0, le=200)


class FollowUp(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    conversation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expected_last_turn_id: int | None = Field(gt=0, lt=2**63)
    card: Card | None = None
    compact: bool = False
    ignore_memory: bool = False


async def resolve(sessions, scope, follow, question, run):
    access = HistoryScope(scope.account_ids, scope.revision)
    turns = await load_history(sessions, access, follow.conversation_id, request_id=follow.request_id,
                               expected_last_turn_id=follow.expected_last_turn_id, include_overflow=follow.compact)
    last = turns[-1] if turns else None
    if last and last.request_id == follow.request_id:
        if last.question != question:
            raise HistoryConflict("请求编号已使用")
        run.turn_id = last.id
        run.drafts = dict(last.drafts)
        run.answer_parts = last.parts
        refs = [scope.register(s) if s else None
                for s in last.sources]
        scope.selected = tuple(ref for ref in refs if ref)
        await run.collect(sessions, scope)
        cards = dict(zip(scope.selected, run.cards))
        run.cards = [cards.get(ref) for ref in refs]
        return last.answer

    if follow.card:
        source = await pinned_source(sessions, access, follow.conversation_id, follow.card)
        scope.pinned = scope.register(source, visible=False)
    return turns


async def commit(sessions, scope, follow, question, answer, run, *, context_write=None):
    if run.stopping:
        return
    run.turn_id = await save_turn(
        sessions, HistoryScope(scope.account_ids, scope.revision), follow.conversation_id,
        request_id=follow.request_id, expected_last_turn_id=follow.expected_last_turn_id,
        question=question, answer=answer, parts=run.answer_parts, dream_allowed=not follow.ignore_memory,
        sources=tuple(scope.sources[r] for r in scope.selected), drafts=sorted(run.drafts.items()),
        context_write=context_write,
    )
