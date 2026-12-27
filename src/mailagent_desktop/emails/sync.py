"""先同步 INBOX 邮件头，再逐封补齐正文。网络读取期间不持有数据库事务。"""
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from mailagent_desktop.sync_timing import SyncMode, SyncTimer, sync_stage, time_sync

import anyio
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mailagent_desktop.adapters.base import (
    BodyParseError, MessageMissing, MessageTooLarge, ProviderUnavailable,
)
from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.adapters.metadata import EmailMetadata, SyncCursor
from mailagent_desktop.email_accounts.credentials import read_credential
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.storage.database import utc_now
from mailagent_desktop.adapters.parts import Structure
from .models import Attachment, Email, EmailBody, EmailSyncState

BATCH_SIZE = 20


class SyncConflict(Exception):
    """账户不可用，或等待网络期间账户或进度已经变化。"""


@dataclass(frozen=True)
class Position:
    version: int
    oldest: int | None
    latest: int
    checked: datetime
    complete: bool


async def _position(db: AsyncSession, account_id: int) -> Position | None:
    state = await db.scalar(select(EmailSyncState).where(
        EmailSyncState.email_account_id == account_id, EmailSyncState.folder == "INBOX",
    ))
    if state is None:
        return None
    return Position(state.uid_validity, state.oldest_uid, state.last_uid, state.last_synced_at,
                    state.initial_sync_completed)


@dataclass
class SyncProgress:
    # None 表示仍在同步邮件头。进入正文阶段后只统计本次需要补齐的数量。
    body_total: int | None = None
    saved: int = 0
    failed: int = 0


@dataclass(frozen=True)
class Mailbox:
    account_id: int
    binding: int
    address: str
    code: SecretStr


Sessions = async_sessionmaker[AsyncSession]


class SyncResult(TypedDict):
    total: int
    added: int
    saved: int
    failed: int
    mode: SyncMode
    elapsed_ms: int


async def sync_inbox(sessions: Sessions, account_id: int, progress: SyncProgress, *,
                     reparse=False, full=False) -> SyncResult:
    with time_sync() as timer:
        box = await _mailbox(sessions, account_id)
        result, position = await sync_headers(sessions, box, timer, full=full or reparse)
        await sync_bodies(sessions, box, position, progress, reparse=reparse)
    assert timer.mode is not None
    return SyncResult(total=result["total"], added=result["added"], saved=progress.saved,
                      failed=progress.failed, mode=timer.mode, elapsed_ms=timer.elapsed_ms)


async def _mailbox(sessions: Sessions, account_id: int) -> Mailbox:
    async with sessions() as db:
        account = await db.get(EmailAccount, account_id)
        if not account or account.provider != "qq" or account.status != "active":
            raise SyncConflict
        return Mailbox(account_id, account.binding_version, account.email,
                       await read_credential(db, account_id))


async def sync_headers(sessions: Sessions, box: Mailbox, timer: SyncTimer, *,
                       full: bool) -> tuple[dict[str, int], Position]:
    sync_stage("读取本地进度")
    account_id = box.account_id
    async with sessions() as db:
        position = await _position(db, account_id)
        cursor = None
        known = set()
        if position and position.complete and not full:
            cursor = SyncCursor(position.version, position.latest)
        elif position:
            known = set(await db.scalars(select(Email.uid).where(
                Email.email_account_id == account_id, Email.folder == "INBOX",
                Email.uid_validity == position.version,
            )))

    async def save(version: int, messages: list[EmailMetadata], complete: bool) -> None:
        nonlocal position
        async with sessions.begin() as db:
            # 先申请写锁再核对版本，避免并发同步时读快照过期。事务内不请求 IMAP。
            await db.connection(execution_options={"immediate": True})
            current = await db.get(EmailAccount, account_id)
            if (not current or current.status != "active" or current.binding_version != box.binding
                    or await _position(db, account_id) != position):
                raise SyncConflict
            mailbox = dict(email_account_id=account_id, folder="INBOX")
            latest, oldest = 0, None
            if position and position.version == version:
                latest, oldest = position.latest, position.oldest
            if messages:
                values = [
                    dict(**mailbox, uid_validity=version, uid=m.uid, subject=m.subject,
                         sender=m.sender, recipients=m.recipients, received_at=m.received_at,
                         **m.reply_fields())
                    for m in messages
                ]
                await db.execute(insert(Email).values(values).on_conflict_do_nothing(
                    index_elements=["email_account_id", "folder", "uid_validity", "uid"],
                ))
                latest = max(latest, messages[-1].uid)
                oldest = min(oldest or messages[0].uid, messages[0].uid)
            checked = utc_now()
            changes = dict(uid_validity=version, last_uid=latest, oldest_uid=oldest,
                           last_synced_at=checked, initial_sync_completed=complete)
            await db.execute(insert(EmailSyncState).values(**mailbox, **changes)
                             .on_conflict_do_update(index_elements=["email_account_id", "folder"],
                                                    set_=changes))
        position = Position(version, oldest, latest, checked, complete)

    def transfer() -> dict[str, int]:
        # imaplib 全程在同一工作线程中运行，每次提交成功后再读取下一批。
        with get_adapter("qq").header_reader(box.address, box.code, cursor=cursor) as reader:
            version, total, uids, read = reader
            same = position is not None and position.version == version
            incremental = cursor is not None and same
            timer.mode = "incremental" if incremental else "full"
            high = position.latest if same else 0
            missing = [uid for uid in uids if not same or uid not in known]
            # 增量从小到大推进，断线后能从最后一批继续。全量先补新信再向前补历史。
            if incremental:
                sequences = (missing,)
            else:
                newer = [uid for uid in missing if high and uid > high]
                older = [uid for uid in reversed(missing) if not high or uid <= high]
                sequences = (newer, older)
            remaining = len(missing)
            if not remaining:
                sync_stage("保存邮件头和进度")
                anyio.from_thread.run(save, version, [], True)
            for sequence in sequences:
                for offset in range(0, len(sequence), BATCH_SIZE):
                    ids = sorted(sequence[offset:offset + BATCH_SIZE])
                    sync_stage("读取邮件头")
                    messages = read(ids)
                    if [m.uid for m in messages] != ids:
                        raise ProviderUnavailable("邮件头返回不完整")
                    remaining -= len(ids)
                    # 全量完成标记与最后一批邮件头在同一事务中写入。
                    sync_stage("保存邮件头和进度")
                    anyio.from_thread.run(save, version, messages, incremental or remaining == 0)
            return {"total": total, "added": len(missing)}

    result = await anyio.to_thread.run_sync(transfer)
    assert position is not None  # 空收件箱也会写入版本。
    return result, position


async def sync_bodies(sessions: Sessions, box: Mailbox, position: Position,
                      progress: SyncProgress, *, reparse=False) -> None:
    async def check(db: AsyncSession) -> None:
        current = await db.get(EmailAccount, box.account_id)
        if (not current or current.status != "active" or current.binding_version != box.binding
                or await _position(db, box.account_id) != position):
            raise SyncConflict

    sync_stage("查询待处理正文")
    query = (
        select(Email.id, Email.uid, EmailBody.email_id.is_not(None),
               (EmailBody.body_text == ""))
        .outerjoin(EmailBody, EmailBody.email_id == Email.id)
        .where(Email.email_account_id == box.account_id, Email.folder == "INBOX",
               Email.uid_validity == position.version)
    )
    if not reparse:
        query = query.where((Email.parts_checked == 0) |
                            (Email.body_error.is_(None) & EmailBody.email_id.is_(None)))
    async with sessions() as db:
        await check(db)
        pending = (await db.execute(query.order_by(Email.uid.desc()))).all()
    progress.body_total = len(pending)
    if not pending:
        return

    async def save(email_id: int, uid: int, structure: Structure | None,
                   body: str | None, error: str | None) -> None:
        async with sessions.begin() as db:
            # 先申请写锁再核对版本，避免并发同步时读快照过期。事务内不请求 IMAP。
            await db.connection(execution_options={"immediate": True})
            await check(db)
            if await db.scalar(query.where(Email.id == email_id, Email.uid == uid)) is None:
                raise SyncConflict
            email = await db.get(Email, email_id)
            if structure:
                for part in structure.attachments:
                    await db.execute(insert(Attachment).values(
                        email_id=email_id, part_id=part.part_id,
                        filename=part.filename or f"附件-{part.part_id}",
                        content_type=part.content_type, encoding=part.encoding,
                        size_bytes=part.size_bytes,
                    ).on_conflict_do_nothing(index_elements=["email_id", "part_id"]))
            email.parts_checked = 1
            has_body = await db.scalar(select(EmailBody.email_id).where(EmailBody.email_id == email_id))
            if has_body is None:
                email.body_error = error
                if body is not None:
                    db.add(EmailBody(email_id=email_id, body_text=body))
            elif body:
                # 重新解析时保留已有正文，除非取得新的非空文本。
                existing = await db.get(EmailBody, email_id)
                existing.body_text = body
                email.body_error = None
        if error:
            progress.failed += 1
        else:
            progress.saved += 1

    def transfer() -> None:
        with get_adapter("qq").body_reader(
            box.address, box.code, uid_validity=position.version,
        ) as read:
            for email_id, uid, has_body, empty in pending:
                sync_stage("读取解析正文及附件信息")
                structure = body = error = None
                try:
                    structure = read.structure(uid)
                    if reparse or not has_body or empty:
                        body = read.text(uid, structure)
                except MessageTooLarge:
                    error = "too_large"
                except MessageMissing:
                    error = "missing"
                except BodyParseError:
                    error = "parse_error"
                sync_stage("保存正文及附件信息")
                anyio.from_thread.run(save, email_id, uid, structure, body, error)

    await anyio.to_thread.run_sync(transfer)
