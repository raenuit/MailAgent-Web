"""本地收件箱查询。暂停同步或授权失效时仍可读本地副本。"""
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import LargeBinary, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mailagent_desktop.email_accounts.models import EmailAccount
from .models import Attachment, Email, EmailBody, EmailSyncState
from .search_cache import SearchCache, SearchSnapshot
from .schemas import EmailDetail, EmailPage, EmailSummary, SearchCoverage


def _current_inbox():
    """列表和详情只读当前 UIDVALIDITY 的收件箱。"""
    return (
        select(Email.id, Email.email_account_id, EmailAccount.email.label("account_email"),
               Email.sender, Email.subject, Email.received_at,
               select(func.count(Attachment.id)).where(Attachment.email_id == Email.id)
               .correlate(Email).scalar_subquery().label("attachment_count"))
        .join(EmailAccount, EmailAccount.id == Email.email_account_id)
        .join(EmailSyncState, and_(
            EmailSyncState.email_account_id == Email.email_account_id,
            EmailSyncState.folder == Email.folder,
            EmailSyncState.uid_validity == Email.uid_validity,
        ))
        .where(Email.folder == "INBOX")
    )


async def source_rows(session: AsyncSession, ids: list[int]):
    if not ids:
        return {}
    query = _current_inbox().with_only_columns(
        Email.id, Email.ref, Email.email_account_id, Email.uid_validity, Email.uid, Email.subject, Email.sender,
        Email.received_at,
    ).where(Email.id.in_(ids))
    return {row.id: row for row in await session.execute(query)}


async def analysis_rows(session: AsyncSession, ids: list[int], *, byte_limit: int):
    """只取本批次完整正文，过大的正文留在 SQLite 中。"""
    body = EmailBody.body_text
    size = func.length(func.cast(body, LargeBinary))
    text = case((size <= byte_limit, body))
    query = (_current_inbox().outerjoin(EmailBody, EmailBody.email_id == Email.id)
             .with_only_columns(Email.id, Email.ref, Email.email_account_id, Email.uid_validity,
                                Email.received_at, func.substr(Email.subject, 1, 300).label("subject"),
                                func.substr(Email.sender, 1, 160).label("sender"),
                                text.label("text"), Email.body_error, EmailBody.email_id.label("body_id"))
             .where(Email.id.in_(ids)))
    return {row.id: row for row in await session.execute(query)}


async def get_email(session: AsyncSession, email_id: int, *,
                    source: tuple[int, int] | None = None) -> EmailDetail | None:
    query = (
        _current_inbox()
        .add_columns(Email.recipients, Email.body_error, EmailBody.body_text)
        .outerjoin(EmailBody, EmailBody.email_id == Email.id)
        .where(Email.id == email_id)
    )
    if source is not None:
        owner, version = source
        query = query.where(Email.email_account_id == owner, Email.uid_validity == version)
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        return None
    fields = dict(row)
    fields["received_at"] = row.received_at.replace(tzinfo=UTC)
    return EmailDetail(**fields)


class SearchExpired(Exception):
    """结果已失效，需要用原条件重新搜索。"""


class SearchTooBroad(Exception):
    """候选过多，需在匹配正文前缩小时间或发件人范围。"""


def _owners():
    return select(EmailAccount.id, EmailAccount.email, EmailAccount.status,
                  EmailSyncState.uid_validity).outerjoin(EmailSyncState, and_(
        EmailSyncState.email_account_id == EmailAccount.id, EmailSyncState.folder == "INBOX",
    )).order_by(EmailAccount.id)


AGENT_SNIPPET_LENGTH = 150


async def _search_page(session: AsyncSession, result: EmailPage, ids: Sequence[int], keyword: str,
                       account_ids: frozenset[int] | None = None):
    if not ids:
        return
    # 只对当页 ID 提取片段，不再执行候选范围的关键词过滤。IN 本身不保证顺序。
    query = _current_inbox().where(Email.id.in_(ids))
    if keyword or account_ids is not None:
        body = EmailBody.body_text
        pos = func.instr(func.lower(body), func.lower(keyword)) if keyword else 0
        if account_ids is not None:
            # 工具搜索只取当页片段。无关键词或仅主题命中时从开头截取。
            start = func.max(1, pos - (AGENT_SNIPPET_LENGTH - len(keyword)) // 2) if keyword else 1
            snippet = func.substr(body, start, AGENT_SNIPPET_LENGTH)
        else:
            snippet = case((pos > 0, func.substr(body, func.max(1, pos - 12), len(keyword) + 45)))
        query = query.outerjoin(EmailBody, EmailBody.email_id == Email.id).add_columns(snippet.label("snippet"))
    if account_ids is not None:
        query = query.add_columns(Email.ref).where(Email.email_account_id.in_(account_ids))
    rows = {row.id: row for row in await session.execute(query)}
    if len(rows) != len(ids):
        raise SearchExpired
    result.items = [_summary(rows[mid]) for mid in ids]


def _summary(row) -> EmailSummary:
    fields = dict(row._mapping)
    fields["received_at"] = row.received_at.replace(tzinfo=UTC)
    return EmailSummary(**fields)


async def checked_snapshot(session: AsyncSession, cache: SearchCache, search_id: str,
                           account_ids: frozenset[int] | None) -> SearchSnapshot:
    snapshot = cache.get(search_id)
    if snapshot is None:
        raise SearchExpired
    if account_ids is not None and (not account_ids or snapshot.versions.keys() != account_ids):
        raise SearchExpired
    owners = _owners().where(EmailAccount.id.in_(snapshot.versions))
    versions = {row.id: row.uid_validity for row in await session.execute(owners)}
    if versions != snapshot.versions:
        cache.discard(search_id)
        raise SearchExpired
    return snapshot


async def cached_page(session: AsyncSession, cache: SearchCache, search_id: str,
                      page: int, page_size: int, *, account_ids: frozenset[int] | None = None,
                      offset: int | None = None) -> EmailPage:
    snapshot = await checked_snapshot(session, cache, search_id, account_ids)
    if offset is None:
        offset = (page - 1) * page_size
    result = EmailPage(page=page, page_size=page_size, total=len(snapshot.ids), items=[],
                       coverage=list(snapshot.coverage), search_id=search_id)
    try:
        await _search_page(session, result, snapshot.ids[offset:offset + page_size],
                           snapshot.keyword, account_ids)
    except SearchExpired:
        cache.discard(search_id)
        raise
    if cache.get(search_id) is not snapshot:
        raise SearchExpired
    return result


async def list_emails(session: AsyncSession, *, page: int, page_size: int,
                      account_id: int | None = None, q: str = "", sender: str = "",
                      start: datetime | None = None, end: datetime | None = None,
                      cache: SearchCache | None = None, account_ids: frozenset[int] | None = None,
                      max_candidates: int | None = None) -> EmailPage:
    inbox = _current_inbox()
    if account_ids is not None:
        if not account_ids or account_id is not None:
            raise ValueError("需要明确且非空的邮箱范围")
        inbox = inbox.where(Email.email_account_id.in_(account_ids))
    if account_id is not None:
        inbox = inbox.where(Email.email_account_id == account_id)

    if sender:
        inbox = inbox.where(func.instr(func.lower(Email.sender), func.lower(sender)) > 0)
    # 浏览器传入本地日界线对应的绝对时刻，结束时刻不包含在内。
    if start:
        inbox = inbox.where(Email.received_at >= start.astimezone(UTC))
    if end:
        inbox = inbox.where(Email.received_at < end.astimezone(UTC))

    offset = (page - 1) * page_size
    order = (Email.received_at.desc(), Email.id.desc())
    result = EmailPage(total=0, page=page, page_size=page_size, items=[])
    if not q and account_ids is None:
        result.total = await session.scalar(inbox.with_only_columns(func.count(Email.id)))
        if offset < result.total:
            query = inbox.order_by(*order).limit(page_size).offset(offset)
            result.items = [_summary(row) for row in await session.execute(query)]
        return result

    if max_candidates is not None:
        overflow = inbox.with_only_columns(Email.id).offset(max_candidates).limit(1)
        if await session.scalar(overflow) is not None:
            raise SearchTooBroad

    # 受限查询即使没有关键词，也需要覆盖统计和稳定的有序 ID 快照。
    generation = cache.generation if cache else None
    inbox = inbox.outerjoin(EmailBody, EmailBody.email_id == Email.id)
    stats = inbox.with_only_columns(
        Email.email_account_id, func.count(Email.id), func.count(EmailBody.email_id),
    ).group_by(Email.email_account_id)
    counts = {owner: (count, checked) for owner, count, checked in await session.execute(stats)}
    owners = _owners()
    if account_ids is not None:
        owners = owners.where(EmailAccount.id.in_(account_ids))
    if account_id is not None:
        owners = owners.where(EmailAccount.id == account_id)
    versions = {}
    result.coverage = []
    for owner, address, status, version in await session.execute(owners):
        versions[owner] = version
        count, checked = counts.get(owner, (0, 0))
        result.coverage.append(SearchCoverage(account_id=owner, email=address, status=status,
                                              checked=checked, missing=count - checked))

    query = inbox.with_only_columns(Email.id).order_by(*order)
    if q:
        keyword = func.lower(q)
        query = query.where(or_(func.instr(func.lower(Email.subject), keyword) > 0,
                                func.instr(func.lower(EmailBody.body_text), keyword) > 0))
    # 超出总容量的单次搜索仍可正确翻页，不截断总数，也不挤掉已有缓存。
    ids = [] if cache else None
    page_ids = []
    stream = await session.stream_scalars(query.execution_options(yield_per=2048))
    async for batch in stream.partitions(2048):
        begin = result.total
        result.total += len(batch)
        if begin < offset + page_size and result.total > offset:
            page_ids.extend(batch[max(0, offset - begin):offset + page_size - begin])
        if ids is not None:
            if cache and result.total <= cache.max_ids:
                ids.extend(batch)
            else:
                ids = None
    await _search_page(session, result, page_ids, q, account_ids)
    if cache and cache.generation == generation and ids is not None:
        result.search_id = cache.put(SearchSnapshot(tuple(ids), q, tuple(result.coverage), versions))
    return result
