"""Chat-local conversion IDs and image descriptions, with optional durable storage."""
import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from goydik.application.ports import MediaCache, StorageError
from goydik.domain.memory import DAY

log = logging.getLogger(__name__)


@dataclass
class MediaIndex:
    store: MediaCache | None = None
    local: OrderedDict = field(default_factory=OrderedDict)

    def remember(self, key, value, updated):
        self.local[key] = (value, updated + 30 * DAY)
        self.local.move_to_end(key)
        if len(self.local) > 256:
            self.local.popitem(last=False)

    def clear(self, chat):
        for key in list(self.local):
            if key[0] == chat:
                del self.local[key]

    async def get(self, chat, kind, uid):
        key = chat, kind, uid
        if key in self.local:
            value, expires = self.local[key]
            if expires > time.time():
                self.local.move_to_end(key)
                log.info("media.cache kind=%s hit=memory", kind)
                return value
            del self.local[key]
        if self.store:
            try:
                cached = await asyncio.to_thread(self.store.cached, *key)
                if cached:
                    self.remember(key, cached[:2], cached[2])
                    log.info("media.cache kind=%s hit=database", kind)
                    return cached[:2]
            except StorageError:
                log.warning("media.cache kind=%s error=read", kind)
        log.info("media.cache kind=%s hit=none", kind)

    async def put(self, chat, kind, uid, file_id, about=""):
        key = chat, kind, uid
        self.remember(key, (file_id, about), time.time())
        if self.store:
            try:
                await asyncio.to_thread(self.store.cache, *key, file_id, about)
            except StorageError:
                log.warning("media.cache kind=%s saved=memory_only reason=write_failed", kind)

    async def evict(self, chat, kind, uid):
        key = chat, kind, uid
        self.local.pop(key, None)
        if self.store:
            try:
                await asyncio.to_thread(self.store.evict, *key)
            except StorageError:
                log.warning("Unable to remove stale cached ID")
