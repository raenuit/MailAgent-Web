"""本机编辑器的完整快照保存接口，独立于模型工具。"""
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from mailagent_desktop.adapters.base import AuthorizationRejected, MailboxChanged, ProviderUnavailable
from mailagent_desktop.storage.secrets import CredentialError
from .models import EmailDraft
from .reply import prepare_reply
from . import sending
from .sync import SyncConflict

from .drafts import (
    Draft, DraftConflict, DraftContent, DraftProtectionError, DraftVersionConflict,
    DraftPage, create_draft, delete_draft, draft_page, get_draft, update_draft, undo_ai_edit,
)

router = APIRouter(prefix="/api/drafts")
DraftId = Annotated[str, Path(pattern="^[0-9a-f]{32}$")]
Number = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class Snapshot(DraftContent):
    # 必须提交整份草稿，防止缺字段时把已有正文清空。
    to_addresses: tuple[str, ...] = Field(...)
    cc: tuple[str, ...] = Field(...)
    subject: str = Field(...)
    body: str = Field(...)


class Save(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: Number | None = None
    content: Snapshot


class Create(Save):
    request_id: UUID
    original_email_id: Number | None = None


class Update(Save):
    ai_edit: bool = Field(False, strict=True)
    expected_version: Number


@contextmanager
def _errors():
    try:
        yield
    except DraftVersionConflict as exc:
        raise HTTPException(409, {"message": str(exc),
                                  "current": exc.current.model_dump(mode="json")}) from None
    except DraftConflict as exc:
        raise HTTPException(409, {"message": str(exc)}) from None
    except DraftProtectionError as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("")
async def drafts(request: Request, page: Annotated[int, Query(ge=1, le=2**63 - 1)] = 1,
                 account_id: Annotated[int | None, Query(gt=0, lt=2**63)] = None) -> DraftPage:
    return await draft_page(request.app.state.sessions, account_id=account_id, page=page)


@router.post("")
async def create(request: Request, data: Create) -> Draft:
    with _errors():
        draft = await create_draft(request.app.state.sessions, data.content, account_id=data.account_id,
                                   original_email_id=data.original_email_id, request_id=data.request_id)
        if (draft.content.model_dump() != data.content.model_dump()
                or (data.original_email_id is None and data.account_id != draft.email_account_id)):
            raise DraftVersionConflict(draft)
        return draft


class ReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email_id: Number
    account_id: Number


@router.post("/reply-version")
async def reply_version(request: Request, data: ReplyRequest):
    """对话准备阶段只查本地版本，不解密草稿或连接邮箱。"""
    async with request.app.state.sessions() as db:
        row = (await db.execute(select(EmailDraft.id, EmailDraft.email_account_id, EmailDraft.version).where(
            EmailDraft.original_email_id == data.email_id, EmailDraft.email_account_id == data.account_id
        ))).mappings().one_or_none()
        return dict(row) if row else None


@router.post("/reply-context")
async def reply_context(request: Request, data: ReplyRequest):
    """先找已有回复。没有草稿才补查地址，打开编辑器本身不创建草稿。"""
    sessions = request.app.state.sessions
    async with sessions() as db:
        existing = await db.scalar(select(EmailDraft.id).where(
            EmailDraft.original_email_id == data.email_id, EmailDraft.email_account_id == data.account_id))
    if existing:
        with _errors():
            draft = await get_draft(sessions, existing)
            if draft:
                return {"draft": draft, "needs_review": True}
    try:
        target = await prepare_reply(sessions, email_id=data.email_id, account_id=data.account_id)
    except (SyncConflict, MailboxChanged):
        raise HTTPException(409, "原信或账户已变化，请刷新收件箱。") from None
    except (CredentialError, AuthorizationRejected, ProviderUnavailable):
        raise HTTPException(503, "暂时无法读取回复地址，请检查邮箱连接后重试。") from None
    return {"recipient": target.recipient, "candidates": target.candidates, "needs_review": target.needs_review}


@router.get("/latest-new")
async def latest_new(request: Request, account_id: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    query = select(EmailDraft.id).where(EmailDraft.is_reply.is_(False))
    if account_id is not None:
        query = query.where(EmailDraft.email_account_id == account_id)
    async with request.app.state.sessions() as db:
        return await db.scalar(query.order_by(EmailDraft.updated_at.desc(), EmailDraft.id.desc()).limit(1))


@router.get("/{draft_id}")
async def read(request: Request, draft_id: DraftId) -> Draft:
    with _errors():
        draft = await get_draft(request.app.state.sessions, draft_id)
        if draft is None:
            raise HTTPException(404, "草稿不存在")
        return draft


@router.put("/{draft_id}")
async def update(request: Request, draft_id: DraftId, data: Update) -> Draft:
    with _errors():
        return await update_draft(request.app.state.sessions, draft_id, data.content,
                                  expected_version=data.expected_version, account_id=data.account_id,
                                  ai_edit=data.ai_edit)


@router.post("/{draft_id}/undo")
async def undo(request: Request, draft_id: DraftId,
               expected_version: Annotated[int, Query(ge=1, le=2**63 - 1)]) -> Draft:
    with _errors():
        return await undo_ai_edit(request.app.state.sessions, draft_id, expected_version=expected_version)


@router.delete("/{draft_id}", status_code=204)
async def remove(request: Request, draft_id: DraftId,
                 expected_version: Annotated[int, Query(ge=1, le=2**63 - 1)]):
    with _errors():
        await delete_draft(request.app.state.sessions, draft_id, expected_version=expected_version)


@router.post("/{draft_id}/send-preview")
async def send_preview(request: Request, draft_id: DraftId, data: sending.PreviewRequest):
    with _errors():
        return await request.app.state.reviews.preview(request.app.state.sessions, draft_id, data)


@router.post("/{draft_id}/send")
async def send(request: Request, draft_id: DraftId, data: sending.Confirm):
    with _errors():
        return await request.app.state.reviews.submit(request.app.state.sessions, draft_id, data)


attempt_router = APIRouter(prefix="/api/send-attempts")


@attempt_router.get("/{key}")
async def attempt_status(request: Request, key: DraftId):
    async with request.app.state.sessions() as db:
        row = await db.scalar(select(sending.SendAttempt).where(sending.SendAttempt.idempotency_key == key))
        if not row:
            raise HTTPException(404, "未查到发送记录，请先核对邮箱。")
        return sending.result(row)
