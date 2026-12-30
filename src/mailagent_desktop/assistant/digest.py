"""每日邮件定时简报：复用 ask_mail_mcp 生成新会话，自动支持行内可点击邮件图标。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import re
import time
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select

from mailagent_desktop.storage.database import utc_now

from .chat import ChatRun
from .conversation import FollowUp
from .history import HistoryScope, create_conversation
from .mcp_service import ask_mail_mcp
from .models import ChatConversation, ChatTurn, DigestSettings, ModelSettings
from .settings import authorized_settings

logger = logging.getLogger(__name__)

OLD_DEFAULT_DIGEST_PROMPT = (
    "请检查所有可用邮箱账户的收件箱，统计今天（本地日期 {date}）收到几封新邮件，"
    "逐封列出主题、发件人和时间，并用简洁中文总结重点或待办事项；"
    "如果今天没有新邮件，直接简洁说明即可。"
)
DEFAULT_DIGEST_PROMPT = (
    "请检查所有可用邮箱账户的收件箱，统计本地时间 {start} 至 {end} 之间收到的新邮件"
    "（检索时可用 since={since_date} 初筛，再把邮件日期换算到本地时间精确筛选在 {start} 至 {end} 内）："
    "共几封，逐封列出主题、发件人和本地接收时间，并用简洁中文总结重点或待办事项；"
    "如果该时间段内没有新邮件，直接简洁说明即可。"
)
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
CHECK_INTERVAL_SECONDS = 20.0
INITIAL_DELAY_SECONDS = 3.0
AUTO_RETRY_COOLDOWN_SECONDS = 600.0
STRICT_WINDOW_SECONDS = 120.0


class DigestSettingsInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    enabled: bool
    time_hhmm: str = Field(min_length=5, max_length=5)
    catch_up: bool = True
    prompt: str = Field(min_length=1, max_length=1000)

    @field_validator("time_hhmm")
    @classmethod
    def _validate_time(cls, v: str) -> str:
        if not _TIME_RE.match(v):
            raise ValueError("提醒时间格式须为 HH:MM（24 小时制）")
        return v


def local_now() -> datetime:
    return datetime.now()


def parse_hhmm(value: str) -> tuple[int, int]:
    hh, mm = value.split(":", 1)
    return int(hh), int(mm)


def is_due(row: DigestSettings, now_local: datetime) -> bool:
    if not row.enabled:
        return False
    today = now_local.date().isoformat()
    if row.last_run_date == today:
        return False
    hh, mm = parse_hhmm(row.time_hhmm)
    scheduled = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now_local < scheduled:
        return False
    if row.catch_up:
        return True
    return (now_local - scheduled).total_seconds() < STRICT_WINDOW_SECONDS


def compute_digest_window(now_local: datetime, time_hhmm: str, *, manual: bool = False) -> tuple[datetime, datetime]:
    """定时任务固定取 [昨天 HH:MM, 今天 HH:MM]（无漏无重）；手动立即运行取最近 24 小时。"""
    if manual:
        end_dt = now_local.replace(second=0, microsecond=0)
    else:
        hh, mm = parse_hhmm(time_hhmm)
        end_dt = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return end_dt - timedelta(days=1), end_dt


def format_digest_question(
    prompt: str,
    today_str: str,
    *,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
) -> str:
    text = prompt.strip() or DEFAULT_DIGEST_PROMPT
    if start_dt is None or end_dt is None:
        end_dt = datetime.fromisoformat(today_str).replace(hour=9, minute=0)
        start_dt = end_dt - timedelta(days=1)
    start_str = start_dt.strftime("%Y-%m-%d %H:%M")
    end_str = end_dt.strftime("%Y-%m-%d %H:%M")
    since_date = (start_dt.date() - timedelta(days=1)).isoformat()
    has_placeholder = any(tok in text for tok in ("{start}", "{end}", "{since_date}", "{date}"))
    formatted = (
        text.replace("{start}", start_str)
        .replace("{end}", end_str)
        .replace("{since_date}", since_date)
        .replace("{date}", today_str)
    )
    if has_placeholder:
        return formatted
    return f"统计本地时间区间：{start_str} 至 {end_str}（检索初筛可用 since={since_date}）。\n{formatted}"


def _serialize(row: DigestSettings, *, running: bool) -> dict:
    last_cid = row.last_conversation_id
    return {
        "enabled": bool(row.enabled),
        "time_hhmm": row.time_hhmm,
        "catch_up": bool(row.catch_up),
        "prompt": row.prompt,
        "default_prompt": DEFAULT_DIGEST_PROMPT,
        "last_run_date": row.last_run_date,
        "last_run_at": row.last_run_at.isoformat(sep=" ", timespec="seconds") + "Z" if row.last_run_at else None,
        "last_status": "running" if running else row.last_status,
        "last_error": row.last_error,
        "last_conversation_id": last_cid,
        "has_unread": bool(last_cid and last_cid != row.seen_conversation_id),
        "running": running,
    }


async def _ensure_row(db) -> DigestSettings:
    row = await db.get(DigestSettings, 1)
    if row is None:
        row = DigestSettings(
            id=1,
            enabled=False,
            time_hhmm="09:00",
            catch_up=True,
            prompt=DEFAULT_DIGEST_PROMPT,
            updated_at=utc_now(),
        )
        db.add(row)
        await db.flush()
    elif row.prompt == OLD_DEFAULT_DIGEST_PROMPT:
        row.prompt = DEFAULT_DIGEST_PROMPT
        row.updated_at = utc_now()
        await db.flush()
    return row


async def get_state(sessions, *, running: bool = False) -> dict:
    async with sessions.begin() as db:
        row = await _ensure_row(db)
        return _serialize(row, running=running)


async def update_settings(sessions, data: DigestSettingsInput, *, running: bool = False) -> dict:
    async with sessions.begin() as db:
        row = await _ensure_row(db)
        row.enabled = data.enabled
        row.time_hhmm = data.time_hhmm
        row.catch_up = data.catch_up
        row.prompt = data.prompt
        row.updated_at = utc_now()
        await db.flush()
        return _serialize(row, running=running)


async def mark_seen(sessions, conversation_id: str | None = None, *, running: bool = False) -> dict:
    async with sessions.begin() as db:
        row = await _ensure_row(db)
        if conversation_id is None or row.last_conversation_id == conversation_id:
            row.seen_conversation_id = row.last_conversation_id
            row.updated_at = utc_now()
            await db.flush()
        return _serialize(row, running=running)


class DigestScheduler:
    def __init__(self, app, *, runner=ask_mail_mcp, clock=local_now):
        self._app = app
        self._runner = runner
        self._clock = clock
        self._lock = asyncio.Lock()
        self._loop_task: asyncio.Task | None = None
        self._active_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_auto_failure_mono: float | None = None

    @property
    def running(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def start(self, *, initial_delay: float = INITIAL_DELAY_SECONDS) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._stop.clear()
            self._loop_task = asyncio.create_task(self._loop(initial_delay))

    async def stop(self) -> None:
        self._stop.set()
        tasks = [t for t in (self._loop_task, self._active_task) if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._loop_task = None
        self._active_task = None

    def trigger_manual(self) -> bool:
        if self.running or self._lock.locked():
            return False
        self._active_task = asyncio.create_task(self.run_once(manual=True))
        return True

    async def _loop(self, initial_delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=initial_delay)
            return
        except TimeoutError:
            pass
        while not self._stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("每日邮件简报调度检查异常")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=CHECK_INTERVAL_SECONDS)
                return
            except TimeoutError:
                pass

    async def tick(self) -> bool:
        if self.running or self._lock.locked():
            return False
        now_local = self._clock()
        async with self._app.state.sessions.begin() as db:
            row = await _ensure_row(db)
            due = is_due(row, now_local)
        if not due:
            return False
        if (
            self._last_auto_failure_mono is not None
            and (time.monotonic() - self._last_auto_failure_mono) < AUTO_RETRY_COOLDOWN_SECONDS
        ):
            return False
        self._active_task = asyncio.create_task(self.run_once(manual=False))
        return True

    async def run_once(self, *, manual: bool = False) -> dict:
        async with self._lock:
            sessions = self._app.state.sessions
            now_local = self._clock()
            today_str = now_local.date().isoformat()
            conv_id: str | None = None
            run = ChatRun()
            registry = getattr(self._app.state, "running_agents", None)

            async with sessions.begin() as db:
                row = await _ensure_row(db)
                prompt = row.prompt
                time_hhmm = row.time_hhmm
                row.last_status = "running"
                row.last_error = None
                row.updated_at = utc_now()

            try:
                async with sessions() as db:
                    revision = await db.scalar(authorized_settings().with_only_columns(ModelSettings.revision))
                if not revision:
                    raise PermissionError("请先在 AI 模型设置中完成配置。")
                scope = HistoryScope(revision)
                conv_id = await create_conversation(sessions, scope)
                start_dt, end_dt = compute_digest_window(now_local, time_hhmm, manual=manual)
                question = format_digest_question(prompt, today_str, start_dt=start_dt, end_dt=end_dt)
                follow = FollowUp(
                    conversation_id=conv_id,
                    expected_last_turn_id=None,
                    request_id=uuid.uuid4().hex,
                    compact=False,
                    ignore_memory=True,
                )
                if registry is not None:
                    registry[run.id] = run
                try:
                    await self._runner(
                        sessions,
                        question,
                        run=run,
                        follow=follow,
                        skills=getattr(self._app.state, "skills", None),
                        mcp_pool=getattr(self._app.state, "mcp_pool", None),
                    )
                finally:
                    if registry is not None:
                        registry.pop(run.id, None)

                async with sessions.begin() as db:
                    conv = await db.get(ChatConversation, conv_id)
                    if conv is not None:
                        conv.title = f"每日简报 · {today_str}"
                        conv.updated_at = utc_now()
                    row = await _ensure_row(db)
                    if not manual:
                        row.last_run_date = today_str
                    row.last_run_at = utc_now()
                    row.last_status = "ok"
                    row.last_error = None
                    row.last_conversation_id = conv_id
                    row.updated_at = utc_now()
                    result = _serialize(row, running=False)
                if not manual:
                    self._last_auto_failure_mono = None
                return result
            except asyncio.CancelledError:
                if conv_id is not None:
                    await self._cleanup_empty_conversation(sessions, conv_id)
                async with sessions.begin() as db:
                    row = await _ensure_row(db)
                    if row.last_status == "running":
                        row.last_status = "error"
                        row.last_error = "任务已因服务关闭而取消。"
                        row.updated_at = utc_now()
                raise
            except Exception as exc:
                if conv_id is not None:
                    await self._cleanup_empty_conversation(sessions, conv_id)
                if not manual:
                    self._last_auto_failure_mono = time.monotonic()
                msg = str(exc).strip()[:300] or "生成每日邮件简报失败。"
                async with sessions.begin() as db:
                    row = await _ensure_row(db)
                    row.last_run_at = utc_now()
                    row.last_status = "error"
                    row.last_error = msg
                    row.updated_at = utc_now()
                    return _serialize(row, running=False)

    async def _cleanup_empty_conversation(self, sessions, conv_id: str) -> None:
        try:
            async with sessions.begin() as db:
                count = await db.scalar(
                    select(func.count()).select_from(ChatTurn).where(ChatTurn.conversation_id == conv_id)
                )
                if not count:
                    await db.execute(delete(ChatConversation).where(ChatConversation.id == conv_id))
        except Exception:
            logger.exception("清理失败的空简报会话出错：%s", conv_id)
