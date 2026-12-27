import sqlite3

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mailagent_desktop.adapters.base import AuthorizationRejected
from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.adapters.providers import PROVIDERS

from mailagent_desktop.emails.models import Attachment, Email

from . import repository
from .credentials import set_credential
from .models import EmailAccount
from .schemas import AccountSummary, BindRequest


class InvalidBinding(ValueError):
    pass


class BindingConflict(Exception):
    pass


class DemoBindingDisabled(Exception):
    pass


async def bind_qq(session: AsyncSession, payload: BindRequest) -> AccountSummary:
    provider = PROVIDERS["qq"]
    try:
        email = provider.normalize_address(payload.email)
    except ValueError:
        raise InvalidBinding("请填写数字 QQ 号对应的 @qq.com 地址") from None
    try:
        provider.validate_code(payload.auth_code)
    except AuthorizationRejected:
        raise InvalidBinding("授权码格式有误，请检查空格和特殊字符") from None

    async with session.begin():
        if await repository.is_demo(session):
            raise DemoBindingDisabled
        existing = await repository.find_qq(session, email)
        if existing and existing.status != "auth_required":
            raise BindingConflict
        snapshot = (existing.id, existing.binding_version) if existing else None

    # 只验证收件箱访问权限，不在等待网络时占用数据库事务。
    await get_adapter("qq").inbox_count(email, payload.auth_code)

    try:
        async with session.begin():
            if snapshot:
                account = await repository.reactivate(session, email, *snapshot)
                if account is None:
                    raise BindingConflict
            else:
                account = EmailAccount(provider="qq", account_key=email, email=email,
                                       auth_type="app_password")
            await set_credential(session, account, payload.auth_code)
            result = AccountSummary(id=account.id, email=account.email)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise BindingConflict from None
        raise
    return result


async def remove_qq(session: AsyncSession, account_id: int,
                    delete_files: bool) -> list[Attachment] | None:
    # 同一事务中取得清理清单和删除账户。外键级联清理所有版本的本地邮件。
    async with session.begin():
        await session.connection(execution_options={"immediate": True})
        from mailagent_desktop.emails.models import SendAttempt
        if await session.scalar(select(SendAttempt.id).where(
                SendAttempt.account_id == account_id, SendAttempt.status == "sending")):
            raise BindingConflict
        files = []
        if delete_files:
            files = list(await session.scalars(
                select(Attachment).join(Email, Email.id == Attachment.email_id)
                .where(Email.email_account_id == account_id)
            ))
        removed = await session.scalar(
            delete(EmailAccount).where(EmailAccount.id == account_id, EmailAccount.provider == "qq")
            .returning(EmailAccount.id)
        )
    return files if removed is not None else None
