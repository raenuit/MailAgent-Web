"""账户查询和重新授权时的条件更新。"""
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import EmailAccount
from .schemas import AccountSummary


async def list_accounts(session: AsyncSession) -> list[AccountSummary]:
    rows = await session.execute(
        select(EmailAccount.id, EmailAccount.email).order_by(EmailAccount.id)
    )
    return [AccountSummary(id=row.id, email=row.email) for row in rows]


async def is_demo(session: AsyncSession) -> bool:
    return await session.scalar(
        select(EmailAccount.id).where(EmailAccount.provider == "demo").limit(1)
    ) is not None


async def find_qq(session: AsyncSession, email: str) -> EmailAccount | None:
    return await session.scalar(select(EmailAccount).where(
        EmailAccount.provider == "qq", EmailAccount.account_key == email,
    ))


async def reactivate(session: AsyncSession, email: str, account_id: int,
                     version: int) -> EmailAccount | None:
    # SQLite 不支持 SELECT FOR UPDATE。登录期间变更过的绑定不能被旧结果覆盖。
    return await session.scalar(
        update(EmailAccount)
        .where(EmailAccount.id == account_id, EmailAccount.provider == "qq",
               EmailAccount.account_key == email, EmailAccount.status == "auth_required",
               EmailAccount.binding_version == version)
        .values(status="active", binding_version=version + 1)
        .returning(EmailAccount)
        .execution_options(populate_existing=True)
    )
