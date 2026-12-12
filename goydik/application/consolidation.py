"""Turn aged group conversation into short reusable notes."""
import asyncio
import logging
from dataclasses import dataclass

from goydik.application.ports import ConsolidationModel, ConsolidationRepository, GoydikError, StorageError
from goydik.domain.training import clean_notes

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

    async def run(self):
        while True:
            await asyncio.sleep(CHECK_INTERVAL)
            try:
                await self.once()
            except (StorageError, GoydikError):
                log.warning("Learning batch deferred. Source rows retained.", exc_info=True)
