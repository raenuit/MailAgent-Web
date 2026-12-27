"""回复准备。仅在明确需要回复时补查，阅读邮件不触发网络请求。"""
from dataclasses import dataclass
from email import policy
from email.errors import HeaderParseError
import re

from sqlalchemy import select

from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.email_accounts.credentials import read_credential
from mailagent_desktop.email_accounts.models import EmailAccount
from .models import Email, EmailSyncState
from .sync import Sessions, SyncConflict


@dataclass(frozen=True)
class ReplyTarget:
    account_id: int
    sender_account: str
    recipient: str | None
    candidates: tuple[str, ...]
    needs_review: bool
    in_reply_to: str | None
    references: tuple[str, ...]


def _addresses(name: str, raw: str | None) -> tuple[str, ...]:
    if not raw or "\ufffd" in raw or "\r" in raw or "\n" in raw:
        return ()
    try:
        header = policy.default.header_factory(name, raw)
        addresses = header.addresses
        if header.defects or any(group.display_name is not None for group in header.groups):
            return ()
        if any(not a.username or not a.domain or not a.addr_spec.isprintable() for a in addresses):
            return ()
        return tuple(a.addr_spec for a in addresses)
    except (ValueError, IndexError, HeaderParseError, RecursionError):
        return ()


# 只取简单的 <local@domain>，不把不可信的原始头直接拼进待发邮件。
_ID = re.compile(r"<[^<>\s@\x00-\x1f\x7f]+@[^<>\s@\x00-\x1f\x7f]+>")


def reply_target(account: EmailAccount, mail: Email) -> ReplyTarget:
    if not mail.reply_headers_checked or mail.email_account_id != account.id:
        raise SyncConflict
    sender = _addresses("From", mail.reply_from)
    targets = sender if mail.reply_to is None else _addresses("Reply-To", mail.reply_to)
    recipient = targets[0] if len(targets) == 1 else None
    parent = mail.message_id if _ID.fullmatch(mail.message_id or "") else None
    refs = _ID.findall(mail.references_header or "")
    if mail.references_header is None and _ID.fullmatch(mail.in_reply_to or ""):
        refs.append(mail.in_reply_to)
    if parent and parent not in refs:
        refs.append(parent)
    return ReplyTarget(account.id, account.email, recipient, targets,
                       recipient is None or sender != targets, parent, tuple(refs))


async def _source(db, email_id: int, account_id: int):
    row = (await db.execute(
        select(Email, EmailAccount)
        .join(EmailAccount, EmailAccount.id == Email.email_account_id)
        .join(EmailSyncState, (EmailSyncState.email_account_id == Email.email_account_id)
              & (EmailSyncState.folder == Email.folder)
              & (EmailSyncState.uid_validity == Email.uid_validity))
        .where(Email.id == email_id, Email.email_account_id == account_id,
               Email.folder == "INBOX", EmailAccount.status == "active",
               EmailAccount.provider.in_(("qq", "practice", "demo")))
    )).one_or_none()
    if row is None:
        raise SyncConflict
    return row


async def prepare_reply(sessions: Sessions, *, email_id: int, account_id: int) -> ReplyTarget:
    async with sessions() as db:
        mail, account = await _source(db, email_id, account_id)
        if mail.reply_headers_checked:
            return reply_target(account, mail)
        if account.provider != "qq":
            # 旧练习库没有回复头，绝不为模拟账户连接 IMAP。
            return ReplyTarget(account.id, account.email, None, (), True, None, ())
        binding, address = account.binding_version, account.email
        version, uid = mail.uid_validity, mail.uid
        credential = await read_credential(db, account_id)

    headers = await get_adapter("qq").fetch_reply_headers(
        address, credential, uid_validity=version, uid=uid,
    )
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        mail, account = await _source(db, email_id, account_id)
        if (account.binding_version != binding or account.email != address
                or mail.uid_validity != version or mail.uid != uid or headers.uid != uid):
            raise SyncConflict
        if not mail.reply_headers_checked:
            for key, value in headers.reply_fields().items():
                setattr(mail, key, value)
        return reply_target(account, mail)
