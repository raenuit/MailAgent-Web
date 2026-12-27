"""批量分析的调用边界。每次问答独立计数，同一服务共享并发名额。"""
import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

MAX_BATCH_REQUESTS = 40
MAX_BATCH_CONCURRENCY = 3

T = TypeVar("T")


class BatchLimitReached(Exception):
    """调用方停止安排新批次，保留已完成的覆盖统计。"""


class BatchBudget:
    def __init__(self, slots: asyncio.Semaphore, *, concurrency: int = MAX_BATCH_CONCURRENCY):
        if type(concurrency) is not int or not 1 <= concurrency <= MAX_BATCH_CONCURRENCY:
            raise ValueError("批量并发名额超出范围")
        self.concurrency = concurrency
        self.active = self.peak = 0
        # 同一问答的多个执行器也共用本轮宽度，先排本轮的队，再占应用名额。
        self._question_slots = asyncio.Semaphore(concurrency)
        self._slots = slots
        self._used = 0

    @property
    def used(self) -> int:
        return self._used

    @property
    def remaining(self) -> int:
        return MAX_BATCH_REQUESTS - self._used

    async def request(self, send: Callable[[], Awaitable[T]], *,
                      check_access: Callable[[], Awaitable[None]]) -> T:
        """传入延迟创建请求的函数。等待期间取消不扣次数，派发后的失败也计数。"""
        if not self.remaining:
            raise BatchLimitReached
        async with self._question_slots, self._slots:
            await check_access()
            # 同一事件循环内从检查到扣减没有 await，多个批次不能用掉同一份余额。
            if not self.remaining:
                raise BatchLimitReached
            self._used += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                result = await send()
            finally:
                self.active -= 1
            await check_access()
            return result
