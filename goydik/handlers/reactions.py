"""Match Telegram reaction events to replies, including those still being recorded."""
import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial

from goydik.application.ports import StateRepository, StorageError
from goydik.domain.feedback import reply_feedback
from goydik.handlers.messages import strip_mention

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

    async def wait_for_deliveries(self):
        # Await only sends already started in this chat. No DB connection is held.
        if self.pending:
            await asyncio.gather(*(done.wait() for done in self.pending))

    async def record_reply(self, store: StateRepository, update, bot):
        msg = update.effective_message
        parent = msg.reply_to_message
        if (msg.chat_id >= 0 or not parent or parent.chat_id != msg.chat_id
                or not parent.from_user or parent.from_user.id != bot.id
                or not msg.from_user or msg.from_user.is_bot or msg.sender_chat
                or msg.forward_origin or parent.forward_origin
                or msg.has_protected_content or parent.has_protected_content):
            return
        feedback = reply_feedback(strip_mention(msg.text or "", bot.username))
        if not feedback and not update.edited_message:
            return
        await self.wait_for_deliveries()
        try:
            matched = await asyncio.to_thread(store.record_reply_feedback, msg.chat_id, parent.message_id,
                                              msg.from_user.id, msg.message_id, feedback,
                                              int((msg.edit_date or msg.date).timestamp()), update.update_id)
            log.info("feedback.reply message=%s matched=%s kind=%s edited=%s", parent.message_id,
                     matched, feedback.kind if feedback else "neutral", bool(update.edited_message))
        except StorageError:
            log.warning("Could not save text feedback for message %s", parent.message_id, exc_info=True)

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
        await self.wait_for_deliveries()
        try:
            matched = bool(await asyncio.to_thread(save))
            if matched:
                self.matched += 1
            log.info("feedback.reaction message=%s anonymous=%s matched=%s received=%s total_matched=%s errors=%s",
                     message, bool(update.message_reaction_count), matched, self.received, self.matched, self.errors)
        except StorageError:
            self.errors += 1
            log.warning("Could not save reaction for message %s", message, exc_info=True)
