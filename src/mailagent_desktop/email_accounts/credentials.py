"""只保存本地账户的授权码密文。调用方负责验证授权码和提交事务。"""
import asyncio
import json

from pydantic import SecretStr
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from mailagent_desktop.storage.secrets import CredentialError, dpapi as _dpapi

from .models import EmailAccount

_VERSION = b"MA\x02"


def _context(account: EmailAccount) -> bytes:
    fields = [account.id, account.provider, account.account_key, account.email, account.auth_type]
    if not all(fields):
        raise CredentialError("邮箱绑定信息不完整")
    return _VERSION + json.dumps(fields, separators=(",", ":")).encode()


async def set_credential(session: AsyncSession, account: EmailAccount, code: SecretStr) -> None:
    """传入尚未 add 的新账户或本会话已加载的账户。重授权版本由绑定服务管理。"""
    if not isinstance(code, SecretStr) or not code.get_secret_value().strip():
        raise CredentialError("授权码不能为空")
    new = inspect(account).transient
    if not new and (account not in session or not inspect(account).persistent):
        raise CredentialError("邮箱账户不属于当前会话")
    # 新账户需要先取得 SQLite 分配的稳定 ID。占位值仅在保存点内存在，
    # 即使调用者捕获异常再提交，也不会留下未加密的账户记录。
    async with session.begin_nested():
        if new:
            account.credential_ciphertext = b"\x00"
            session.add(account)
            await session.flush()
        encrypted = await asyncio.to_thread(
            _dpapi, code.get_secret_value().encode(), _context(account), protect=True,
        )
        account.credential_ciphertext = _VERSION + encrypted


async def read_credential(session: AsyncSession, account_id: int) -> SecretStr:
    """只为可同步的账户显式加载凭证。"""
    row = await session.scalar(
        select(EmailAccount).where(EmailAccount.id == account_id, EmailAccount.status == "active")
        .options(undefer(EmailAccount.credential_ciphertext))
    )
    if row is None:
        raise CredentialError("邮箱账户不存在或已暂停授权")
    blob = row.credential_ciphertext
    if not blob or not blob.startswith(_VERSION) or len(blob) == len(_VERSION):
        raise CredentialError("不支持的凭证格式，请重新授权")
    plain = await asyncio.to_thread(_dpapi, blob[len(_VERSION):], _context(row), protect=False)
    try:
        return SecretStr(plain.decode())
    except UnicodeDecodeError:
        raise CredentialError("邮箱凭证格式异常") from None
