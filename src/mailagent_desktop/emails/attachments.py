"""只按数据库 ID 操作附件。路径由服务端生成，打开时重新校验。"""
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from mailagent_desktop.adapters.base import (
    AuthorizationRejected, MailboxChanged, MessageMissing, MessageTooLarge, ProviderUnavailable,
)
from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.adapters.parts import Part
from mailagent_desktop.email_accounts.credentials import CredentialError, read_credential
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.storage.database import utc_now
from .models import Attachment, Email, EmailSyncState

router = APIRouter(prefix="/api/attachments")
MAX_ATTACHMENT = 64 * 1024 * 1024
AUTO = {".txt", ".pdf", ".png", ".jpeg", ".jpg", ".gif"}
MANUAL = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".zip", ".7z", ".rar", ".csv"}


def _query():
    return (select(Attachment, Email, EmailAccount)
            .join(Email, Attachment.email_id == Email.id)
            .join(EmailAccount, Email.email_account_id == EmailAccount.id)
            .join(EmailSyncState, (EmailSyncState.email_account_id == Email.email_account_id)
                  & (EmailSyncState.folder == Email.folder)
                  & (EmailSyncState.uid_validity == Email.uid_validity))
            .where(Email.folder == "INBOX"))


def cache_path(root: Path, a: Attachment, owner: int) -> Path:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\u202a-\u202e\u2066-\u2069]', "_", a.filename).strip(" .")
    ext = Path(name).suffix.lower()
    if ext not in AUTO | MANUAL:
        name = name[:80] + ".download"
    else:
        name = name[:-len(ext)][:80] + ext
    path = root / "attachments" / str(owner) / str(a.email_id) / f"{a.id}_{name}"
    for component in [path, *path.parents]:
        if component == root:
            break
        if component.is_symlink() or component.is_junction():
            raise HTTPException(409, "附件路径不可用")
    if not path.resolve().is_relative_to(root):
        raise HTTPException(409, "附件路径不可用")
    return path


def remove_cached_files(root: Path, owner: int, attachments: list[Attachment]) -> int:
    """仅清理索引对应的本地文件，绝不递归删除用户目录。"""
    failed = 0
    for attachment in attachments:
        try:
            path = cache_path(root, attachment, owner)
            path.unlink(missing_ok=True)
        except (OSError, HTTPException, RuntimeError):
            failed += 1
            continue
        # 目录中可能还有用户另存的文件，只在空目录时清理。
        try:
            path.parent.rmdir()
            path.parent.parent.rmdir()
        except OSError:
            pass
    return failed


def _summary(root, row):
    a, mail, owner = row
    return dict(id=a.id, email_id=mail.id, filename=a.filename, content_type=a.content_type,
                size_bytes=a.size_bytes, local=cache_path(root, a, owner.id).is_file(), subject=mail.subject,
                sender=mail.sender, account_email=owner.email, received_at=mail.received_at.isoformat()+"Z",
                auto=Path(a.filename).suffix.lower() in AUTO)


@router.get("")
async def attachments(request: Request, email_id: int | None = Query(None, ge=1, le=2**63-1),
                      page: int = Query(1, ge=1, le=10**8), q: str = Query("", max_length=120)):
    query = _query()
    if email_id:
        query = query.where(Attachment.email_id == email_id)
    if q:
        query = query.where(Attachment.filename.icontains(q, autoescape=True))
    async with request.app.state.sessions() as db:
        count = await db.scalar(query.with_only_columns(func.count(Attachment.id)))
        query = query.order_by(Email.received_at.desc(), Email.id.desc(), Attachment.id)
        if not email_id:
            query = query.limit(20).offset((page - 1) * 20)
        rows = (await db.execute(query)).all()
    return {"total": count, "items": [_summary(request.app.state.data_dir, r) for r in rows]}


def _publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        if os.name == "nt":
            with open(str(temp_path) + ":Zone.Identifier", "w", encoding="ascii") as mark:
                mark.write("[ZoneTransfer]\nZoneId=3\n")
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _open(path: Path):
    with path.open("rb") as stream:
        head = stream.read(2048)
    signatures = {".pdf": b"%PDF-", ".png": b"\x89PNG\r\n\x1a\n",
                  ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff", ".gif": b"GIF8"}
    if path.suffix == ".txt":
        if b"\0" in head:
            return False
    elif path.suffix not in signatures or not head.startswith(signatures[path.suffix]):
        return False
    os.startfile(str(path))
    return True


async def _action(state, attachment_id, action):
    root = state.data_dir
    query = _query().where(Attachment.id == attachment_id)
    async with state.sessions() as db:
        row = (await db.execute(query)).one_or_none()
        if not row:
            raise HTTPException(404, "附件不存在或邮件版本已变化")
        a, mail, owner = row
        path = cache_path(root, a, owner.id)
        local = path.is_file()
        if not local:
            if action == "folder":
                raise HTTPException(404, "本地文件已移走，请重新下载")
            if owner.provider != "qq" or owner.status != "active":
                raise HTTPException(409, "邮箱不可用，无法下载")
            code = await read_credential(db, owner.id)

    if not local:
        def download():
            with get_adapter("qq").body_reader(owner.email, code, uid_validity=mail.uid_validity) as reader:
                part = Part(a.part_id, a.content_type, a.encoding, a.size_bytes)
                return reader.section(mail.uid, part, MAX_ATTACHMENT)

        data = await anyio.to_thread.run_sync(download)
        async with state.sessions.begin() as db:
            # 与移除账户互斥。先取得写锁，再复核归属并发布文件，网络等待不持锁。
            await db.connection(execution_options={"immediate": True})
            current = (await db.execute(query)).one_or_none()
            if (not current or current[2].binding_version != owner.binding_version
                    or current[2].status != "active" or current[1].uid != mail.uid
                    or current[1].uid_validity != mail.uid_validity
                    or current[0].part_id != a.part_id or cache_path(root, current[0], owner.id) != path):
                raise HTTPException(409, "附件信息已变化，请刷新")
            await anyio.to_thread.run_sync(_publish, path, data)
            current[0].downloaded_at = utc_now()

    cache_path(root, a, owner.id)
    if action == "folder":
        subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "explorer.exe"), "/select,", str(path)])
    opened = action == "open" and await anyio.to_thread.run_sync(_open, path)
    return {"local": True, "opened": opened, "relative_path": path.relative_to(root).as_posix()}


@router.post("/{attachment_id}/{action}")
async def operate(request: Request, attachment_id: int, action: str):
    if action not in ("open", "download", "folder") or not 0 < attachment_id < 2**63:
        raise HTTPException(404, "无效的附件操作")
    state = request.app.state
    if attachment_id in state.downloading:
        raise HTTPException(409, "文件处理中，请稍后再试")
    state.downloading.add(attachment_id)
    try:
        async with state.file_slots:
            return await _action(state, attachment_id, action)
    except MessageTooLarge:
        raise HTTPException(413, "附件传输大小超过 64 MiB，请在原邮箱下载") from None
    except (AuthorizationRejected, CredentialError):
        raise HTTPException(403, "请检查邮箱授权") from None
    except (MailboxChanged, MessageMissing):
        raise HTTPException(409, "远端邮件已变化或移除") from None
    except ProviderUnavailable:
        raise HTTPException(502, "附件读取失败，请重试") from None
    except (OSError, SQLAlchemyError):
        raise HTTPException(500, "文件操作失败，请检查本地空间、权限和默认打开程序") from None
    finally:
        state.downloading.discard(attachment_id)
