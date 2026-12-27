"""一次串行同步共用一只秒表。AnyIO 会将当前上下文传给工作线程。"""
import logging
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Literal

SyncMode = Literal["full", "incremental"]
logger = logging.getLogger("uvicorn.error.mailagent.sync")


class SyncTimer:
    def __init__(self):
        self.started = self.last = perf_counter()
        self.stage = "准备账户"
        self.seconds = defaultdict(float)
        self.mode: SyncMode | None = None
        self.elapsed_ms = 0

    def switch(self, stage: str):
        now = perf_counter()
        self.seconds[self.stage] += now - self.last
        self.last = now
        self.stage = stage


_current = ContextVar[SyncTimer | None]("sync_timer", default=None)


def sync_stage(stage: str):
    # 绑定邮箱、单独读取附件等操作不参与同步计时。
    timer = _current.get()
    if timer is not None:
        timer.switch(stage)


@contextmanager
def time_sync():
    timer = SyncTimer()
    token = _current.set(timer)
    status = "中断"
    try:
        yield timer
        status = "结束"
    finally:
        _current.reset(token)
        timer.switch("结束")
        timer.elapsed_ms = round((timer.last - timer.started) * 1000)
        details = "，".join(f"{name} {value:.3f}s" for name, value in timer.seconds.items())
        logger.info("同步%s [%s] %s，总耗时 %.3fs", status, timer.mode or "unknown",
                    details, timer.elapsed_ms / 1000)
