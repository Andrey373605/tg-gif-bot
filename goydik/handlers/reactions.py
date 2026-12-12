"""Match Telegram reaction events to replies, including those still being recorded."""
import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial

from goydik.application.ports import StorageError

log = logging.getLogger(__name__)


def emoji_key(reaction):
    if emoji := getattr(reaction, "emoji", None):
        return emoji
    if custom := getattr(reaction, "custom_emoji_id", None):
        return "custom:" + custom
    return str(reaction.type)


def reaction_score(emojis):
    return -1 if emojis & {"👎", "💩"} else int(bool(emojis & {"🤣", "😂", "😁", "🔥", "👍", "❤", "❤️", "😈"}))


@dataclass
class ReactionTracker:
    """One per Telegram chat. Only counters and in-flight writes live here."""

    received: int = 0
    matched: int = 0
    errors: int = 0
    pending: set[asyncio.Event] = field(default_factory=set)

    @contextmanager
    def delivery(self):
        # The client can see the reply even before sendMessage returns its ID.
        done = asyncio.Event()
        self.pending.add(done)
        try:
            yield
        finally:
            self.pending.remove(done)
            done.set()

    async def record(self, store, update):
        event = update.message_reaction_count or update.message_reaction
        chat, message = event.chat.id, event.message_id
        changed = int(event.date.timestamp())
        if update.message_reaction_count:
            items = []
            for entry in event.reactions:
                if entry.total_count > 0:
                    emoji = emoji_key(entry.type)
                    items.append(dict(emojis=[emoji], count=entry.total_count, score=reaction_score({emoji}),
                                      changed=changed, anonymous=True))
            save = partial(store.reaction_counts, chat, message, items, changed, update.update_id)
        else:
            actor = event.user or event.actor_chat
            if not actor or (event.user and event.user.is_bot):
                return
            emojis = {emoji_key(r) for r in event.new_reaction}
            save = partial(store.vote, chat, message, actor.id, reaction_score(emojis), emojis=emojis,
                           changed=changed, seq=update.update_id)

        self.received += 1
        # Await only sends already started in this chat. No DB connection is held.
        if self.pending:
            await asyncio.gather(*(done.wait() for done in self.pending))
        try:
            if await asyncio.to_thread(save):
                self.matched += 1
                log.info("Matched reaction update for message %s", message)
            else:
                log.debug("No matching reply or superseded reaction for message %s", message)
        except StorageError:
            self.errors += 1
            log.warning("Could not save reaction for message %s", message, exc_info=True)
