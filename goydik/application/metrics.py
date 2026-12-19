"""Keep model selection synchronous and persist small batches outside the reply path."""
import asyncio
import logging
import time
from collections import deque
from contextvars import Context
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

    def order(self, models, task, busy=(), *, fixed_count=1):
        return self.router.order(models, task, self.clock(), busy, fixed_count=fixed_count)

    def observe(self, task, model, milliseconds, outcome, fallback, parallel, *, key_slot=None):
        sample = Attempt(uuid4().hex, int(self.clock()), task, model, milliseconds, outcome, fallback, parallel)
        self.router.observe(sample)
        log.info("model.attempt id=%s task=%s model=%s outcome=%s ms=%s fallback=%s parallel=%s slot=%s",
                 sample.token[:12], task, model, outcome, milliseconds, fallback, parallel,
                 key_slot if key_slot is not None else "-")
        if self.store:
            if len(self.pending) == self.pending.maxlen:
                log.warning("model.metrics dropped=1 reason=queue_full")
            self.pending.append(sample)
            if self.worker is None or self.worker.done():
                # A batch can span unrelated chats, so do not inherit a single request trace.
                self.worker = Context().run(asyncio.create_task, self._save_soon())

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
                    retained = batch[:self.pending.maxlen - len(self.pending)]
                    self.pending.extendleft(reversed(retained))
                    log.warning("model.metrics deferred=%d pending=%d dropped=%d",
                                len(retained), len(self.pending), len(batch) - len(retained))
                    return
                log.info("model.metrics accepted=%d pending=%d", len(batch), len(self.pending))

    async def close(self):
        if self.worker:
            await self.worker
        await self.flush()
        if self.pending:
            log.warning("model.metrics unsaved_on_shutdown=%d", len(self.pending))
