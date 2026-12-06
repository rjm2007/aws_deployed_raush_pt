"""Per-step millisecond timings for hot endpoints: one log line per request, e.g.
[ab12cd34] v2/create timing total=1830ms parse=1 lead+ref=95 idem+engine=170 live+patient=820 create=790 writes=96"""

import time

from app.core.logger import logger


class StepTimer:
    def __init__(self, rid: str, name: str) -> None:
        self.rid, self.name = rid, name
        self._t0 = self._last = time.perf_counter()
        self._steps: list[tuple[str, int]] = []

    def mark(self, step: str) -> None:
        """Time since the previous mark (or start) is booked under `step`."""
        now = time.perf_counter()
        self._steps.append((step, round((now - self._last) * 1000)))
        self._last = now

    def done(self) -> None:
        total = round((time.perf_counter() - self._t0) * 1000)
        steps = " ".join(f"{k}={v}" for k, v in self._steps)
        logger.info("[%s] %s timing total=%sms %s", self.rid, self.name, total, steps)
