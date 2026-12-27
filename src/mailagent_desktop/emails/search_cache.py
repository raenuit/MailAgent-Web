"""只在当前应用的事件循环中使用。缓存查询快照，不保存邮件正文或片段。"""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from uuid import uuid4

from .schemas import SearchCoverage


@dataclass(frozen=True)
class SearchSnapshot:
    ids: tuple[int, ...]
    keyword: str
    coverage: tuple[SearchCoverage, ...]
    versions: dict[int, int | None]


class SearchCache:
    def __init__(self, *, ttl=1800, max_entries=20, max_ids=200_000):
        if ttl <= 0 or max_entries < 1 or max_ids < 1:
            raise ValueError("搜索缓存容量和有效期必须为正数")
        self.ttl = ttl
        self.max_entries = max_entries
        self.max_ids = max_ids
        self._entries: OrderedDict[str, SearchSnapshot] = OrderedDict()
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._size = 0
        self.generation = 0

    def discard(self, key: str):
        snapshot = self._entries.pop(key, None)
        if snapshot is not None:
            self._size -= len(snapshot.ids)
            self._timers.pop(key).cancel()

    def _touch(self, key: str):
        self._entries.move_to_end(key)
        if key in self._timers:
            self._timers[key].cancel()
        self._timers[key] = asyncio.get_running_loop().call_later(self.ttl, self.discard, key)

    def put(self, snapshot: SearchSnapshot) -> str:
        if len(snapshot.ids) > self.max_ids:
            raise ValueError("超出搜索缓存容量")
        while len(self._entries) >= self.max_entries or self._size + len(snapshot.ids) > self.max_ids:
            self.discard(next(iter(self._entries)))
        key = uuid4().hex
        self._entries[key] = snapshot
        self._size += len(snapshot.ids)
        self._touch(key)
        return key

    def get(self, key: str) -> SearchSnapshot | None:
        snapshot = self._entries.get(key)
        if snapshot is not None:
            if self._timers[key].when() <= asyncio.get_running_loop().time():
                self.discard(key)
                return None
            self._touch(key)
        return snapshot

    def remove_account(self, account_id: int):
        # 已经开始的读取可能仍在旧的 SQLite 快照上，禁止它重新填入缓存。
        self.generation += 1
        for key, snapshot in list(self._entries.items()):
            if account_id in snapshot.versions:
                self.discard(key)

    def clear(self):
        for key in list(self._entries):
            self.discard(key)
