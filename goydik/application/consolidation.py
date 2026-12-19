"""Learn from group conversations and archive processed examples in place."""
import asyncio
import logging
import time
from dataclasses import dataclass, field

from goydik.application.ports import ConsolidationModel, ConsolidationRepository, GoydikError, StorageError
from goydik.domain.training import clean_notes
from goydik.domain.group_humor import COOLDOWN, HumorWindow, verified_jokes
from goydik.domain.group_learning import REVIEW_INTERVAL, review_batch, transcript, verified_insights

log = logging.getLogger(__name__)
BATCH_SIZE = 16
MAX_BATCH_SIZE = 96
MIN_AGE_SECONDS = 0
CHECK_INTERVAL = 60


@dataclass
class Consolidator:
    store: ConsolidationRepository
    model: ConsolidationModel
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    async def once(self):
        batch = await asyncio.to_thread(self.store.pending_batch, BATCH_SIZE, MIN_AGE_SECONDS, limit=MAX_BATCH_SIZE)
        if batch is None:
            return False
        chat, ids, turns = batch
        positive = sum(turn["score"] > 0 for turn in turns)
        negative = sum(turn["score"] < 0 for turn in turns)
        log.info("db.batch start first_id=%d last_id=%d size=%d positive=%d negative=%d",
                 ids[0], ids[-1], len(ids), positive, negative)
        items = await self.model.consolidate(turns)
        notes = clean_notes(items)
        if notes is None:
            raise GoydikError("Invalid training notes")
        status = "saved" if notes else "filtered" if items else "empty"
        stats = dict(status=status, first_id=ids[0], last_id=ids[-1], positive=positive, negative=negative,
                     model_items=len(items), accepted=len(notes))
        saved = await asyncio.to_thread(self.store.finish_batch, chat, ids, notes, stats=stats)
        if saved:
            log.info("db.batch status=%s archived=%s model_items=%s notes_saved=%s",
                     status, len(ids), len(items), len(notes))
        else:
            log.info("db.skip learned_batches reason=source_changed_or_processed first_id=%s", ids[0])
        return saved

    async def review_group(self, chat: int, window: HumorWindow, now: int):
        batch = review_batch(window, now)
        if not batch:
            return False
        window.next_review = now + CHECK_INTERVAL
        messages = transcript(batch)

        def changed():
            return any(window.samples.get(i) is not s for i, s in batch) or transcript(batch) != messages

        known = await asyncio.to_thread(self.store.group_knowledge, chat)
        if changed():
            return False
        items = await self.model.study_group(messages, known)
        if changed():
            log.info("db.group_learning skipped=evidence_changed")
            return False
        notes = verified_insights(items, batch)
        counts = await asyncio.to_thread(self.store.save_insights, chat, notes) if notes else {}
        for _, sample in batch:
            sample.reviewed = True
        window.next_review = now + REVIEW_INTERVAL
        window.next_check = max(window.next_check, now + REVIEW_INTERVAL)
        log.info("db.group_learning messages=%d proposed=%d saved=%s", len(batch), len(items), counts)
        return True

    async def learn_group(self, chat: int, window: HumorWindow, now: int):
        before = len(window.samples)
        cases = window.candidates(now)
        if not cases:
            reason = "cooldown" if now < window.next_check else "insufficient_evidence"
            log.info("db.skip group_humor reason=%s buffered=%s expired=%s speakers=%s reacted=%s wait_s=%s",
                     reason, len(window.samples), before - len(window.samples),
                     len({s.author for s in window.samples.values()}),
                     sum(bool(s.reactions) for s in window.samples.values()), max(0, window.next_check - now))
            return False
        window.next_check = now + COOLDOWN
        revision = window.revision
        payload = [dict(case=i, examples=examples) for i, (_, _, examples) in enumerate(cases, 1)]
        items = await self.model.interpret_jokes(payload)
        if revision != window.revision:
            log.info("db.skip group_humor reason=evidence_changed")
            return False
        notes = verified_jokes(items, cases)
        if notes:
            await asyncio.to_thread(self.store.save_group_jokes, chat, notes)
        for _, ids, _ in cases:
            for mid in ids:
                # Keep the conversation available for the broader style and context review.
                if mid in window.samples:
                    window.samples[mid].joke_checked = True
        log.info("db.group_humor cases=%s model_items=%s accepted=%s", len(cases), len(items), len(notes))
        return True

    async def run(self, windows=None):
        next_humor = time.monotonic() + CHECK_INTERVAL
        while True:
            self.wake.clear()
            try:
                more = await self.once()
            except (StorageError, GoydikError) as error:
                log.warning("db.batch deferred error=%s next_check_s=%s", type(error).__name__, CHECK_INTERVAL)
                # Do not let a flood of new turns hammer a failing provider.
                await asyncio.sleep(CHECK_INTERVAL)
                more = True
            if windows and time.monotonic() >= next_humor:
                next_humor = time.monotonic() + CHECK_INTERVAL
                now = int(time.time())
                for chat, window in sorted(windows(), key=lambda pair: pair[1].next_review):
                    try:
                        if await self.review_group(chat, window, now) or await self.learn_group(chat, window, now):
                            break
                    except (StorageError, GoydikError) as error:
                        log.warning("db.group_learning deferred error=%s", type(error).__name__)
                        break
            if not more:
                wait = max(0, next_humor - time.monotonic()) if windows else CHECK_INTERVAL
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
