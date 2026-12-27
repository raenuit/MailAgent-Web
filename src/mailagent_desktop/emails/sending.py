"""仅供本机核对页使用，不向聊天工具注册。"""
import asyncio
from dataclasses import dataclass
from hashlib import sha256

from secrets import token_urlsafe
from time import monotonic
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import undefer

from mailagent_desktop.adapters import qq_smtp
from mailagent_desktop.email_accounts.credentials import read_credential
from mailagent_desktop.storage.database import utc_now
from mailagent_desktop.storage.secrets import CredentialError
from mailagent_desktop.email_accounts.models import EmailAccount
from .drafts import DraftConflict, DraftContent, _open
from .models import EmailDraft, SendAttempt
from .reply import _addresses, _source, reply_target
from .sync import SyncConflict


class Review(BaseModel):
    model_config = ConfigDict(frozen=True)
    draft_id: str
    version: int
    account_id: int
    binding_version: int
    sender: str
    original_id: int | None
    content: DraftContent = Field(repr=False)
    in_reply_to: str | None
    references: tuple[str, ...]


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(gt=0)
    account_id: int = Field(gt=0, le=2**63 - 1)


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    checked_unknown: bool = False
    token: str = Field(min_length=32, max_length=100, repr=False)
    idempotency_key: str = Field(pattern="^[0-9a-f]{32}$")


def validate(sender, content):
    if not content.to_addresses or not content.body.strip():
        raise DraftConflict("请填写收件人和正文。")
    for address in (sender, *content.to_addresses, *content.cc):
        if (not address.isascii() or _addresses("To", address) != (address,)
                or any(c in address for c in '\r\n<> ,;\\\t"') or len(address) > 254):
            raise DraftConflict("请检查邮箱地址，使用完整的英文邮箱地址，不带显示名。")
    if not content.subject.isprintable():
        raise DraftConflict("主题不能包含换行或控制字符。")


async def snapshot(db, draft_id, expected):
    row = await db.get(EmailDraft, draft_id, options=[
        undefer(EmailDraft.ciphertext), undefer(EmailDraft.undo_ciphertext)])
    if not row or row.version != expected.expected_version or row.email_account_id != expected.account_id:
        raise DraftConflict("草稿版本或发件账户已变化，请重新打开草稿核对。")
    account = await db.get(EmailAccount, row.email_account_id)
    if (not account or account.provider != "qq" or account.status != "active"
            or row.binding_version != account.binding_version):
        raise DraftConflict("仅支持已授权且绑定未变化的 QQ 邮箱。")
    draft = await _open(row)
    validate(account.email, draft.content)
    parent, refs = None, ()
    if row.is_reply:
        try:
            mail, owner = await _source(db, row.original_email_id, account.id)
            target = reply_target(owner, mail)
        except SyncConflict:
            raise DraftConflict("原信或回复信息已失效，请重新打开原信核对。") from None
        parent, refs = target.in_reply_to, target.references
    return Review(draft_id=row.id, version=row.version, account_id=account.id,
                  binding_version=row.binding_version, sender=account.email, original_id=row.original_email_id,
                  content=draft.content, in_reply_to=parent, references=refs)


@dataclass(frozen=True)
class Ticket:
    expires: float
    draft_id: str
    expected: PreviewRequest
    fingerprint: bytes
    previous: int | None
    key: str


async def latest(db, draft_id):
    return await db.scalar(select(SendAttempt).where(SendAttempt.draft_id == draft_id)
                           .order_by(SendAttempt.id.desc()).limit(1))


def fingerprint(review):
    return sha256(review.model_dump_json().encode()).digest()


def result(row):
    return dict(id=row.idempotency_key, status=row.status, message=row.error_message)


class Reviews:
    def __init__(self):
        self.pending = {}
        self.tasks = set()
        self.enabled = True

    async def recover(self, sessions):
        async with sessions.begin() as db:
            await db.execute(update(SendAttempt).where(SendAttempt.status == "sending").values(
                status="unknown", error_message=qq_smtp.UNKNOWN, finished_at=utc_now()))

    async def preview(self, sessions, draft_id, expected):
        if not self.enabled:
            raise DraftConflict("同一数据库已有发信服务，请在先启动的窗口操作。")
        async with sessions() as db:
            review = await snapshot(db, draft_id, expected)
            previous = await latest(db, draft_id)
            if previous and previous.status == "sending":
                raise DraftConflict("正在发送，请勿重复提交。")
        now = monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v.expires > now}
        if len(self.pending) >= 64:
            self.pending.pop(next(iter(self.pending)))
        token, key = token_urlsafe(32), uuid4().hex
        self.pending[token] = Ticket(now + 300, draft_id, expected, fingerprint(review),
                                     previous.id if previous else None, key)
        return dict(review=review, token=token, idempotency_key=key,
                    previous=result(previous) if previous else None)

    def check(self, draft_id, data):
        ticket = self.pending.get(data.token)
        if (not ticket or ticket.expires <= monotonic() or ticket.key != data.idempotency_key
                or ticket.draft_id != draft_id):
            raise DraftConflict("核对信息已失效，请返回草稿重新核对。")
        return ticket

    async def submit(self, sessions, draft_id, data):
        # 请求断开不能取消正在执行的同步 SMTP，也不能提前解锁草稿。
        task = asyncio.create_task(self._submit(sessions, draft_id, data))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return await asyncio.shield(task)

    async def _submit(self, sessions, draft_id, data):
        async with sessions.begin() as db:
            await db.connection(execution_options={"immediate": True})
            existing = await db.scalar(select(SendAttempt).where(
                SendAttempt.idempotency_key == data.idempotency_key))
            if existing:
                if existing.draft_id != draft_id:
                    raise DraftConflict("发送请求与草稿不匹配。")
                return result(existing)
            ticket = self.check(draft_id, data)
            review = await snapshot(db, draft_id, ticket.expected)
            previous = await latest(db, draft_id)
            if (ticket.fingerprint != fingerprint(review)
                    or ticket.previous != (previous.id if previous else None)
                    or (previous and previous.status == "sending")):
                raise DraftConflict("内容或发送状态已变化，请先核对发送记录。")
            if previous and previous.status == "unknown" and not data.checked_unknown:
                raise DraftConflict(qq_smtp.UNKNOWN)
            try:
                credential = await read_credential(db, review.account_id)
            except CredentialError:
                raise DraftConflict("无法读取 QQ 邮箱授权码，请重新授权。") from None
            message_id = f"<{uuid4().hex}@{review.sender.rsplit('@', 1)[1]}>"
            attempt = SendAttempt(draft_id=draft_id, draft_version=review.version, account_id=review.account_id,
                                  binding_version=review.binding_version, idempotency_key=ticket.key,
                                  message_id=message_id, status="sending")
            db.add(attempt)
            await db.flush()
            attempt_id = attempt.id
        self.pending.pop(data.token, None)
        try:
            status, message = await asyncio.to_thread(qq_smtp.deliver, review, message_id, credential)
        except Exception:
            status, message = "unknown", qq_smtp.UNKNOWN
        async with sessions.begin() as db:
            await db.connection(execution_options={"immediate": True})
            attempt = await db.get_one(SendAttempt, attempt_id)
            attempt.status, attempt.error_message, attempt.finished_at = status, message, utc_now()
            if status == "accepted":
                from mailagent_desktop.memory.style_samples import finalize_sent_sample
                await finalize_sent_sample(db, draft_id, review.account_id,
                                           review.content.subject, review.content.body)
                await db.execute(delete(EmailDraft).where(
                    EmailDraft.id == draft_id, EmailDraft.version == review.version,
                    EmailDraft.email_account_id == review.account_id))
            return result(attempt)
