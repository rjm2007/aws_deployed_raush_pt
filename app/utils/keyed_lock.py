"""
One asyncio.Lock per key, removed again when nobody holds or waits for it (bug 9: the old
`dict.setdefault(key, asyncio.Lock())` maps grew forever).

These locks only work inside ONE process: the API must run with a single uvicorn worker
(Dockerfile / docker-compose: no --workers). With several workers two retries of the same booking could
run at the same time in different processes. A cross-process lock comes with Postgres (Part B).
"""

import asyncio
from contextlib import asynccontextmanager


class KeyedLocks:
    def __init__(self) -> None:
        self._locks: dict = {}   # key -> [lock, holders + waiters]

    @asynccontextmanager
    async def hold(self, key):
        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._locks.get(key) is entry:
                del self._locks[key]

    def __len__(self) -> int:
        return len(self._locks)

    def __contains__(self, key) -> bool:
        return key in self._locks

    def clear(self) -> None:
        self._locks.clear()
