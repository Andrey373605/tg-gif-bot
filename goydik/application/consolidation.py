"""Turn aged group conversation into short reusable notes."""
import asyncio
import logging
import time
from dataclasses import dataclass

from goydik.application.ports import ConsolidationModel, ConsolidationRepository, GoydikError, StorageError
from goydik.domain.training import clean_notes
from goydik.domain.group_humor import COOLDOWN, HumorWindow, verified_jokes

log = logging.getLogger(__name__)
BATCH_SIZE = 24
MIN_AGE_SECONDS = 15 * 60
CHECK_INTERVAL = 60


@dataclass
class Consolidator:
    store: ConsolidationRepository
    model: ConsolidationModel

    async def once(self):
        batch = await asyncio.to_thread(self.store.pending_batch, BATCH_SIZE, MIN_AGE_SECONDS)
        if batch is None:
            return False
        chat, ids, turns = batch
        notes = clean_notes(await self.model.consolidate(turns))
        if notes is None:
            raise GoydikError("Invalid training notes")
        saved = await asyncio.to_thread(self.store.finish_batch, chat, ids, notes)
        if saved:
            log.info("Consolidated %s turns into %s notes for chat %s", len(ids), len(notes), chat)
        return saved

    async def learn_group(self, chat: int, window: HumorWindow, now: int):
        cases = window.candidates(now)
        if not cases:
            return False
        window.next_check = now + COOLDOWN
        revision = window.revision
        payload = [dict(case=i, examples=examples) for i, (_, _, examples) in enumerate(cases, 1)]
        items = await self.model.interpret_jokes(payload)
        if revision != window.revision:
            return False
        notes = verified_jokes(items, cases)
        if notes:
            await asyncio.to_thread(self.store.save_group_jokes, chat, notes)
        for _, ids, _ in cases:
            for mid in ids:
                window.samples.pop(mid, None)
        log.info("Learned %s local jokes from %s cases in chat %s", len(notes), len(cases), chat)
        return True

    async def run(self, windows=None):
        while True:
            await asyncio.sleep(CHECK_INTERVAL)
            try:
                await self.once()
            except (StorageError, GoydikError):
                log.warning("Learning batch deferred. Source rows retained.", exc_info=True)
            if windows:
                now = int(time.time())
                for chat, window in windows():
                    try:
                        if await self.learn_group(chat, window, now):
                            break
                    except (StorageError, GoydikError):
                        log.warning("Group humor analysis deferred", exc_info=True)
                        break
