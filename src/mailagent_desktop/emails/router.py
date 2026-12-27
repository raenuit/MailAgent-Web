from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request

from pydantic import AwareDatetime

from .repository import SearchExpired, cached_page, get_email, list_emails
from .schemas import EmailDetail, EmailPage

router = APIRouter(prefix="/api/emails")


@router.get("", response_model_exclude_unset=True)
async def inbox(
    request: Request,
    page: Annotated[int, Query(ge=1, le=2**63 - 1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    account_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    search_id: Annotated[str | None, Query(pattern="^[a-f0-9]{32}$")] = None,
    q: Annotated[str, Query(max_length=120)] = "",
    sender: Annotated[str, Query(max_length=254)] = "",
    start: AwareDatetime | None = None,
    end: AwareDatetime | None = None,
) -> EmailPage:
    if start and end and start >= end:
        raise HTTPException(422, "结束时间必须晚于开始时间")
    async with request.app.state.sessions() as session:
        cache = request.app.state.search_cache
        if search_id:
            if account_id is not None or q or sender or start or end:
                raise HTTPException(422, "翻页时不能更改搜索条件")
            try:
                return await cached_page(session, cache, search_id, page, page_size)
            except SearchExpired:
                raise HTTPException(410, "搜索结果已失效，请重新搜索") from None
        return await list_emails(session, page=page, page_size=page_size, account_id=account_id,
                                 q=q.strip(), sender=sender.strip(), start=start, end=end, cache=cache)


@router.get("/{email_id}", response_model_exclude_unset=True)
async def detail(request: Request, email_id: Annotated[int, Path(ge=1, le=2**63 - 1)]) -> EmailDetail:
    async with request.app.state.sessions() as session:
        email = await get_email(session, email_id)
    if email is None:
        raise HTTPException(status_code=404, detail="邮件不存在或已失效")
    return email
