"""在授权范围内做参数化查询。续页只能使用本任务签发的标记。"""
import json
from datetime import UTC, date, datetime, time, timedelta

from pydantic import BaseModel, ConfigDict, Field, model_validator

from pydantic_core import PydanticCustomError

from mailagent_desktop.agent.context import INPUT_BYTES
from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.emails.search_cache import SearchCache
from mailagent_desktop.emails.repository import (
    SearchExpired, SearchTooBroad, cached_page, list_emails,
)

MAX_CANDIDATES = 5000


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    q: str = Field(default="", max_length=100, description="主题或正文包含的一个连续片段，不查发件人。无需限定内容时省略")
    sender: str = Field(default="", max_length=160, description="发件人字段包含的名称或地址片段。找某人或机构发来的信时优先填此项")
    days: int | None = Field(default=None, ge=1, le=366, description="含今天的最近几个本地自然日")
    start: date | None = Field(default=None, description="本地起始日期 YYYY-MM-DD，含当日")
    end: date | None = Field(default=None, description="本地结束日期 YYYY-MM-DD，含当日")
    limit: int = Field(default=20, ge=0, le=200, description="首次搜索的预览条数上限，最新在前。需要筛选时可多取几封预览。0 只取统计和整组引用，不返回预览或翻页标记")
    cursor: str | None = Field(default=None, pattern=r"^P[0-9a-f]{16}$", description="续页只传 cursor。每页条数与筛选条件已保存在标记中，禁止同时传 limit、sender、q 或日期")

    @model_validator(mode="after")
    def valid_range(self):
        if self.cursor and self.model_fields_set != {"cursor"}:
            raise PydanticCustomError("cursor_only", "续页只传 cursor，不得同时传 limit 或筛选条件")
        if self.days and (self.start or self.end):
            raise ValueError("相对天数与日期范围不能同时使用")
        if self.start and self.end and self.start > self.end:
            raise ValueError("日期顺序错误")
        for value in (self.start, self.end):
            if value and not 1971 <= value.year <= 9998:
                raise ValueError("日期超出范围")
        return self

    def bounds(self, today):
        start, end = self.start, self.end
        if self.days:
            start, end = today - timedelta(days=self.days - 1), today
        # 每个边界独立按系统本地时区转换，SQLite 用 UTC 半开区间。
        return (
            datetime.combine(start, time.min).astimezone(UTC) if start else None,
            datetime.combine(end + timedelta(days=1), time.min).astimezone(UTC) if end else None,
        )


def _escaped_bytes(text):
    # 工具结果本身是 JSON 字符串，嵌入模型消息时还要再转义一次。外层引号已计入消息外壳。
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


async def search_mail(db, scope, args: SearchArgs):
    # 每个并发查询暂存自己的快照，避免完成顺序左右共享 LRU 缓存。
    cache = scope.cache if args.cursor else SearchCache(max_entries=1, max_ids=scope.cache.max_ids)
    offset = 0
    try:
        if args.cursor:
            if args.cursor not in scope.pages:
                raise ToolError("续页标记无效，请重新搜索")
            key, page, page_size, offset = scope.pages[args.cursor]
            result = await cached_page(db, scope.cache, key, page, page_size,
                                       account_ids=scope.account_ids, offset=offset)
        else:
            page_size = args.limit
            start, end = args.bounds(scope.today)
            result = await list_emails(
                db, page=1, page_size=page_size, q=args.q, sender=args.sender,
                start=start, end=end, cache=cache, account_ids=scope.account_ids,
                max_candidates=MAX_CANDIDATES,
            )
    except SearchTooBroad:
        raise ToolError(f"候选邮件超过 {MAX_CANDIDATES} 封，请缩小日期或发件人范围") from None
    except SearchExpired:
        raise ToolError("搜索快照已失效，请重新搜索") from None

    snapshot = cache.get(result.search_id)
    if not args.cursor:
        cache.clear()
    if snapshot is None:
        raise ToolError("搜索快照已失效，请重新搜索")

    def finish(content_budget):
        if not args.cursor:
            result.search_id = scope.cache.put(snapshot)
        elif scope.cache.get(result.search_id) is not snapshot:
            raise ToolError("搜索快照已失效，请重新搜索")
        return _page(scope, args, result, snapshot, offset, page_size, content_budget)

    return finish


def _page(scope, args, result, snapshot, offset, page_size, content_budget):
    coverage = result.coverage or []
    items, sources = [], {}
    payload = {
        "search_ref": scope.search_ref(result.search_id),
        "total": result.total, "items": items, "next_cursor": None,
        "checked": sum(c.checked for c in coverage), "missing": sum(c.missing for c in coverage),
        "unsynced_accounts": sum(v is None for v in snapshot.versions.values()),
        "inactive_accounts": sum(c.status != "active" for c in coverage),
    }
    from . import MailSource

    # 预留固定长度的续页标记和引用，只有真正返回的预览才能注册为来源。
    envelope = scope.result({**payload, "next_cursor": "P" + "0" * 16})
    remaining = (INPUT_BYTES if content_budget is None else content_budget) - _escaped_bytes(envelope.content)
    for item in result.items:
        version = snapshot.versions[item.email_account_id]
        source = MailSource(item.email_account_id, item.id, version, item.ref)
        preview = {
            **scope.citation_fields(item.ref, source=source), "ref": item.ref, "subject": (item.subject or "")[:300], "sender": (item.sender or "")[:160],
            "received_at": item.received_at.astimezone().isoformat(), "snippet": item.snippet,
            "body_missing": item.snippet is None,
            "attachment_count": item.attachment_count,
        }
        cost = _escaped_bytes(json.dumps(preview, ensure_ascii=False)) + (2 if items else 0)
        if cost > remaining:
            if not items:
                raise ToolError("当前批次空间不足，请单独搜索或减少同时调用的工具")
            break
        remaining -= cost
        ref = scope.register(source)
        sources[ref] = scope.sources[ref]
        scope.listed.add(ref)
        items.append(preview)
    end_offset = offset + len(items)
    if page_size > 0 and end_offset < result.total:
        payload["next_cursor"] = scope.next_page(result.search_id, result.page + 1, page_size, end_offset)
    stats = scope.searches.setdefault(result.search_id, dict(
        filters=args.model_dump(mode="json", exclude={"cursor", "limit"}, exclude_defaults=True),
        total=result.total, shown=0, missing=sum(c.missing for c in coverage),
        unsynced=sum(v is None for v in snapshot.versions.values()),
        inactive=sum(c.status != "active" for c in coverage),
    ))
    stats["shown"] = max(stats["shown"], end_offset)
    return scope.result(payload, sources=sources, coverage=coverage, activity={
        "kind": "search", **stats, "page": result.page, "returned": len(items),
    })
