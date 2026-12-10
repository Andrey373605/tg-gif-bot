"""Bounded group history and message selection for /briefly."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta


MAX_MESSAGES = 500
MAX_TEXT = 500
FIRST_LOOKBACK = timedelta(days=1)


@dataclass(frozen=True)
class Entry:
    id: int
    topic_id: int | None
    author_id: int | None
    author: str
    date: datetime
    text: str


class History:
    def __init__(self):
        self.messages: dict[int, Entry] = {}
        self.checkpoints: OrderedDict[tuple[int | None, int], int] = OrderedDict()
        self.in_progress: set[tuple[int | None, int | None]] = set()
        self.backfilled_topics: set[int | None] = set()
        self.backfill_lock = asyncio.Lock()

    def record(self, entry, *, edited=False):
        if edited and entry.id not in self.messages:
            return
        if not entry.text:
            self.messages.pop(entry.id, None)
            return
        self.messages[entry.id] = entry
        if len(self.messages) > MAX_MESSAGES:
            evicted = self.messages.pop(min(self.messages))
            if evicted.topic_id in self.backfilled_topics and not any(
                message.topic_id == evicted.topic_id for message in self.messages.values()
            ):
                self.backfilled_topics.discard(evicted.topic_id)

    def select(self, *, topic_id, author_id, before, now, start_at=None, count=None,
               fetched=(), visible_since=None):
        messages_by_id = {entry.id: entry for entry in fetched} | self.messages
        messages = sorted(
            (entry for entry in messages_by_id.values()
             if entry.topic_id == topic_id and entry.id < before
             and (visible_since is None or entry.date > visible_since)),
            key=lambda entry: entry.id,
        )[-MAX_MESSAGES:]
        if count is not None:
            return messages[-count:]
        if start_at is not None:
            return [entry for entry in messages if entry.id >= start_at]

        checkpoint = self.checkpoints.get((topic_id, author_id), 0)
        last_message = 0
        if author_id is not None:
            last_message = next((entry.id for entry in reversed(messages) if entry.author_id == author_id), 0)
        after = max(last_message, checkpoint if checkpoint < before else 0)
        if after:
            return [entry for entry in messages if entry.id > after]
        recent = [entry for entry in messages if now - FIRST_LOOKBACK <= entry.date]
        return recent or messages

    def mark_summarized(self, key, message_id):
        self.checkpoints[key] = max(message_id, self.checkpoints.get(key, 0))
        self.checkpoints.move_to_end(key)
        if len(self.checkpoints) > MAX_MESSAGES:
            self.checkpoints.popitem(last=False)
