"""本机草稿存取。调用方负责用户意图和授权，草稿不调用模型、IMAP 或 SMTP。"""
import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.storage.database import utc_now
from mailagent_desktop.storage.secrets import CredentialError, dpapi
from .models import DraftCreation, Email, EmailDraft, SendAttempt

Sessions = async_sessionmaker[AsyncSession]
WriteGuard = Callable[[AsyncSession], Awaitable[None]]


class DraftConflict(Exception):
    """草稿、关联原信或发件账户已变化。"""


class DraftProtectionError(Exception):
    """不能加密或恢复草稿，禁止退回明文保存。"""


class DraftContent(BaseModel):
    # 草稿允许未填完的地址，发信前另行校验。
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    to_addresses: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    subject: str = ""
    body: str = ""


class DraftInfo(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)
    id: str
    email_account_id: int | None
    binding_version: int | None
    is_reply: bool
    original_email_id: int | None
    version: int
    created_at: datetime
    updated_at: datetime


class Draft(DraftInfo):
    can_undo: bool = False
    content: DraftContent = Field(repr=False)


class DraftVersionConflict(DraftConflict):
    def __init__(self, current: Draft):
        super().__init__("草稿已被修改，未覆盖最新版本")
        self.current = current


def _context(row: EmailDraft, version=None) -> bytes:
    # 仅使用持久化的标识。原信删除后外键置空，仍需能恢复内容。
    return (f"MailAgent/draft/v1/{row.id}/{version if version is not None else row.version}/{row.email_account_id}/"
            f"{row.binding_version}/{int(row.is_reply)}").encode()


async def _seal(row: EmailDraft, content: DraftContent) -> bytes:
    try:
        return await asyncio.to_thread(dpapi, content.model_dump_json().encode(),
                                       _context(row), protect=True)
    except CredentialError:
        raise DraftProtectionError("无法加密草稿，未保存") from None


async def _decrypt(ciphertext, context) -> DraftContent:
    try:
        plain = await asyncio.to_thread(dpapi, ciphertext, context, protect=False)
        return DraftContent.model_validate_json(plain)
    except (CredentialError, ValidationError):
        raise DraftProtectionError("无法读取草稿，请使用原 Windows 用户环境恢复") from None


async def _open(row: EmailDraft) -> Draft:
    content = await _decrypt(row.ciphertext, _context(row))
    return Draft(**DraftInfo.model_validate(row).model_dump(), content=content,
                 can_undo=row.undo_ciphertext is not None)


async def _binding(db: AsyncSession, account_id: int | None) -> int | None:
    if account_id is None:
        return None
    account = await db.get(EmailAccount, account_id)
    if account is None or account.status != "active":
        raise DraftConflict("发件账户不可用")
    return account.binding_version


async def create_draft(sessions: Sessions, content: DraftContent, *,
                       account_id: int | None = None, original_email_id: int | None = None,
                       request_id: UUID | None = None, guard: WriteGuard | None = None,
                       ai_initial: bool = False) -> Draft:
    """新信独立创建。重复起草同一封回复时返回已有内容，不覆盖。"""
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        if guard is not None:
            await guard(db)
        if request_id is not None:
            previous = await db.get(DraftCreation, request_id.hex)
            if previous is not None:
                if previous.draft_id is None:
                    raise DraftConflict("原草稿已删除，请重新发起写作")
                saved = await db.get(EmailDraft, previous.draft_id,
                                     options=[undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext)])
                if (saved is None or saved.original_email_id != original_email_id
                        or saved.is_reply != (original_email_id is not None)
                        or (account_id is not None and saved.email_account_id != account_id)):
                    raise DraftConflict("创建请求与原草稿不匹配")
                return await _open(saved)
        if original_email_id is not None:
            owner = await db.scalar(select(Email.email_account_id).where(Email.id == original_email_id))
            if owner is None or (account_id is not None and account_id != owner):
                raise DraftConflict("原信不存在或账户不匹配")
            account_id = owner
        now = utc_now()
        row = EmailDraft(id=uuid4().hex, email_account_id=account_id,
                         binding_version=await _binding(db, account_id),
                         is_reply=original_email_id is not None, original_email_id=original_email_id,
                         version=1, created_at=now, updated_at=now)
        ciphertext = await _seal(row, content)
        info = DraftInfo.model_validate(row)
        created = await db.scalar(insert(EmailDraft).values(**info.model_dump(), ciphertext=ciphertext)
                                  .on_conflict_do_nothing(index_elements=["original_email_id"])
                                  .returning(EmailDraft.id))
        if created is not None:
            result = Draft(**info.model_dump(), content=content)
            if ai_initial and account_id is not None:
                from mailagent_desktop.memory.style_samples import record_ai_initial
                await record_ai_initial(db, row.id, account_id, row.is_reply,
                                        content.subject, content.body)
        else:
            existing = (await db.scalars(select(EmailDraft).options(undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext))
                                         .where(EmailDraft.original_email_id == original_email_id,
                                                EmailDraft.email_account_id == account_id))).one()
            result = await _open(existing)
        if request_id is not None:
            db.add(DraftCreation(request_id=request_id.hex, draft_id=result.id))
        return result


async def get_draft(sessions: Sessions, draft_id: str) -> Draft | None:
    async with sessions() as db:
        row = await db.get(EmailDraft, draft_id, options=[undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext)])
    return await _open(row) if row else None


async def list_drafts(sessions: Sessions, *, account_id: int | None = None,
                      limit: int = 20, offset: int = 0) -> list[DraftInfo]:
    """仅列元数据，不批量解密正文。全部草稿包括待选账户的新信。"""
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("草稿分页参数无效")
    query = select(EmailDraft).order_by(EmailDraft.updated_at.desc(), EmailDraft.id.desc())
    if account_id is not None:
        query = query.where(EmailDraft.email_account_id == account_id)
    async with sessions() as db:
        rows = await db.scalars(query.limit(limit).offset(offset))
        return [DraftInfo.model_validate(row) for row in rows]


class DraftPreview(DraftInfo):
    send_status: str | None = None
    send_message: str | None = None
    subject: str = ""
    recipient: str = ""
    unreadable: bool = False
    needs_review: bool = False


class DraftPage(BaseModel):
    items: list[DraftPreview]
    total: int
    page: int
    page_size: int


async def draft_page(sessions: Sessions, *, account_id: int | None, page: int) -> DraftPage:
    """只解密当前页。查询结束先释放 SQLite 读快照，不缓存明文。"""
    size = 20
    filters = () if account_id is None else (EmailDraft.email_account_id == account_id,)
    async with sessions() as db:
        total = await db.scalar(select(func.count()).select_from(EmailDraft).where(*filters))
        page = min(page, max(1, (total + size - 1) // size))
        attempt_id = (select(SendAttempt.id).where(SendAttempt.draft_id == EmailDraft.id)
                      .order_by(SendAttempt.id.desc()).limit(1).correlate(EmailDraft).scalar_subquery())
        rows = (await db.execute(
            select(EmailDraft, EmailAccount.binding_version, EmailAccount.status,
                   SendAttempt.status, SendAttempt.error_message)
            .outerjoin(SendAttempt, SendAttempt.id == attempt_id)
            .outerjoin(EmailAccount, EmailDraft.email_account_id == EmailAccount.id)
            .options(undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext)).where(*filters)
            .order_by(EmailDraft.updated_at.desc(), EmailDraft.id.desc())
            .offset((page - 1) * size).limit(size)
        )).all()

    items = []
    for row, binding, status, send_status, send_message in rows:
        info = DraftInfo.model_validate(row).model_dump()
        info.update(send_status=send_status, send_message=send_message)
        review = (row.is_reply and row.original_email_id is None) or (
            row.email_account_id is not None and (row.binding_version != binding or status != "active"))
        try:
            content = (await _open(row)).content
        except DraftProtectionError:
            items.append(DraftPreview(**info, unreadable=True))
            continue
        items.append(DraftPreview(**info, subject=content.subject[:200],
                                  recipient="、".join(content.to_addresses)[:160],
                                  needs_review=review))
    return DraftPage(items=items, total=total, page=page, page_size=size)


async def ensure_editable(db, draft_id):
    if await db.scalar(select(SendAttempt.id).where(
            SendAttempt.draft_id == draft_id, SendAttempt.status == "sending")):
        raise DraftConflict("草稿正在发送，暂时不能修改或删除。")


async def update_draft(sessions: Sessions, draft_id: str, content: DraftContent, *,
                       expected_version: int, account_id: int | None = None,
                       guard: WriteGuard | None = None, ai_edit: bool = False) -> Draft:
    """不传账户时沿用旧绑定。只有新信可以明确选择其他发件账户。"""
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        if guard is not None:
            await guard(db)
        row = await db.get(EmailDraft, draft_id, options=[undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext)])
        if row is None:
            raise DraftConflict("草稿已删除")
        await ensure_editable(db, draft_id)
        if row.version != expected_version:
            raise DraftVersionConflict(await _open(row))
        if row.is_reply and (row.original_email_id is None or
                             (account_id is not None and account_id != row.email_account_id)):
            raise DraftConflict("原信已失效或回复账户不匹配")
        # 换机或密文损坏时，不能用新环境重新加密并覆盖尚可恢复的旧稿。
        await _open(row)
        if account_id is not None and account_id != row.email_account_id:
            ai_edit = False
            row.binding_version = await _binding(db, account_id)
            row.email_account_id = account_id
        elif await _binding(db, row.email_account_id) != row.binding_version:
            raise DraftConflict("邮箱已重新绑定，请复核")
        row.undo_ciphertext = row.ciphertext if ai_edit else None
        row.version += 1
        row.updated_at = utc_now()
        row.ciphertext = await _seal(row, content)
        return Draft(**DraftInfo.model_validate(row).model_dump(), content=content,
                     can_undo=row.undo_ciphertext is not None)


async def undo_ai_edit(sessions: Sessions, draft_id: str, *, expected_version: int) -> Draft:
    async with sessions() as db:
        row = await db.get(EmailDraft, draft_id, options=[undefer(EmailDraft.undo_ciphertext)])
        if not row or row.version != expected_version or not row.undo_ciphertext:
            raise DraftConflict("草稿已变化或没有可撤销的 AI 修改，请核对最新版。")
        previous = await _decrypt(row.undo_ciphertext, _context(row, row.version - 1))
    # 保存时再次校验版本和绑定，成功后清空快照，不生成可反复切换的历史。
    return await update_draft(sessions, draft_id, previous, expected_version=expected_version)


async def delete_draft(sessions: Sessions, draft_id: str, *, expected_version: int) -> None:
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        await ensure_editable(db, draft_id)
        removed = await db.scalar(delete(EmailDraft).where(
            EmailDraft.id == draft_id, EmailDraft.version == expected_version,
        ).returning(EmailDraft.id))
        if removed is None:
            raise DraftConflict("草稿已被修改或删除")
        from mailagent_desktop.memory.style_samples import drop_pending_sample
        await drop_pending_sample(db, draft_id)
