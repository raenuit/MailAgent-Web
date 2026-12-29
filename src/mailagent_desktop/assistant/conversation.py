"""多轮追问的幂等校验与落库提交。"""
from pydantic import BaseModel, ConfigDict, Field

from .history import HistoryConflict, HistoryScope, load_history, save_turn


class FollowUp(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    conversation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expected_last_turn_id: int | None = Field(gt=0, lt=2**63)
    compact: bool = False
    ignore_memory: bool = False


async def resolve(sessions, scope, follow: FollowUp, question: str, run):
    access = HistoryScope(scope.revision)
    turns = await load_history(
        sessions, access, follow.conversation_id,
        request_id=follow.request_id,
        expected_last_turn_id=follow.expected_last_turn_id,
        include_overflow=follow.compact,
    )
    last = turns[-1] if turns else None
    if last and last.request_id == follow.request_id:
        if last.question != question:
            raise HistoryConflict("请求编号已使用")
        run.turn_id = last.id
        return last.answer
    return turns


async def commit(sessions, scope, follow: FollowUp, question: str, answer: str, run, *, context_write=None):
    if run.stopping:
        return
    run.turn_id = await save_turn(
        sessions, HistoryScope(scope.revision), follow.conversation_id,
        request_id=follow.request_id,
        expected_last_turn_id=follow.expected_last_turn_id,
        question=question, answer=answer,
        dream_allowed=not follow.ignore_memory,
        context_write=context_write,
    )
