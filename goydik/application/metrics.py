"""Keep model selection synchronous and persist small batches outside the reply path."""
import asyncio
import logging
import time
from collections import deque
from uuid import uuid4

from goydik.application.ports import MetricsRepository, StorageError
from goydik.domain.routing import Attempt, ModelRouter

log = logging.getLogger(__name__)


class ModelMetrics:
    def __init__(self, store: MetricsRepository | None = None, clock=time.time):
        self.store = store
        self.clock = clock
        self.router = ModelRouter()
        self.pending = deque(maxlen=512)
        self.worker = None
        self.lock = asyncio.Lock()

    async def restore(self):
        if self.store:
            try:
                for sample in await asyncio.to_thread(self.store.recent_attempts):
                    self.router.observe(sample)
            except StorageError:
                log.warning("Model history unavailable, starting with configured order")

    def order(self, models, task, busy=()):
        return self.router.order(models, task, self.clock(), busy)

    def observe(self, task, model, milliseconds, outcome, fallback, parallel):
        sample = Attempt(uuid4().hex, int(self.clock()), task, model, milliseconds, outcome, fallback, parallel)
        self.router.observe(sample)
        if self.store:
            self.pending.append(sample)
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self._save_soon())

    async def _save_soon(self):
        await asyncio.sleep(0.25)
        await self.flush()

    async def flush(self):
        async with self.lock:
            while self.pending:
                batch = [self.pending.popleft() for _ in range(min(64, len(self.pending)))]
                try:
                    await asyncio.to_thread(self.store.save_attempts, batch)
                except StorageError:
                    # Unique attempt IDs make retry safe even on ambiguous commit errors.
                    self.pending.extendleft(reversed(batch[:self.pending.maxlen - len(self.pending)]))
                    log.warning("Model metrics write deferred")
                    return

    async def close(self):
        if self.worker:
            await self.worker
        await self.flush()
