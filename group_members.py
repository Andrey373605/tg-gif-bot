"""Read Telegram group members and messages over MTProto."""

import asyncio
import logging
import math
import os
import time
from datetime import datetime
from typing import NamedTuple

from telethon import TelegramClient, functions, types, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.sessions import MemorySession

import briefly

log = logging.getLogger(__name__)
HISTORY_BATCH = 100
HISTORY_ID_LIMIT = 1000


class IncompleteGroupRoster(Exception):
    """Telegram returned fewer participants than the group member count."""


class GroupPeerUnavailable(Exception):
    """Telethon could not resolve the Bot API chat ID to an MTProto peer."""


class RestrictedHistory(Exception):
    """Telegram did not confirm how far back this member can see."""


class GroupHistory(NamedTuple):
    entries: list[briefly.Entry]
    shared: bool
    visible_since: datetime | None = None
    retry_after: int = 0


class TelegramGroupRoster:
    def __init__(self, token, api_id, api_hash):
        self._token = token
        self._client = TelegramClient(
            MemorySession(), api_id, api_hash, receive_updates=False,
            connection_retries=1, request_retries=1, flood_sleep_threshold=0,
        )
        self._connect_lock = asyncio.Lock()
        self._history_lock = asyncio.Lock()
        self._history_retry_at = 0.0
        self._authorized = False

    @classmethod
    def from_env(cls, token):
        api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
        api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
        if not api_id and not api_hash:
            return None
        if not (api_id.isascii() and api_id.isdecimal() and len(api_id) <= 10
                and 0 < int(api_id) < 2**31 and api_hash):
            log.warning("Group mentions are disabled because the Telegram API credentials are incomplete or invalid")
            return None
        return cls(token, int(api_id), api_hash)

    async def close(self):
        await self._client.disconnect()

    async def _peer(self, chat_id):
        async with self._connect_lock:
            if not self._authorized or not self._client.is_connected():
                await self._client.start(bot_token=self._token)
                self._authorized = True
        try:
            # Resolving it first supplies the supergroup's access hash.
            return await self._client.get_input_entity(chat_id)
        except ValueError as error:
            raise GroupPeerUnavailable from error

    async def members(self, chat_id, expected_count):
        async with asyncio.timeout(20):
            peer = await self._peer(chat_id)
            users = await self._client.get_participants(peer)
        if len(users) < expected_count:
            raise IncompleteGroupRoster
        return [(user.id, utils.get_display_name(user).strip() or str(user.id))
                for user in users if isinstance(user, types.User) and not user.bot and not user.deleted]

    async def recent_messages(self, chat_id, *, topic_id, before, start_at, author_id, limit=briefly.MAX_MESSAGES):
        entries = []
        shared = False
        visible_since = None
        async with self._history_lock:
            retry_after = max(0, math.ceil(self._history_retry_at - time.monotonic()))
            if retry_after:
                return GroupHistory([], False, retry_after=retry_after)

            try:
                async with asyncio.timeout(20):
                    peer = await self._peer(chat_id)
                    full = await self._client(functions.channels.GetFullChannelRequest(peer))
                    shared = not full.full_chat.hidden_prehistory
                    if not shared and start_at is None:
                        visible_since = await self._member_since(peer, before, author_id)
                    lower = max(before - HISTORY_ID_LIMIT, start_at or 1, topic_id or 1,
                                full.full_chat.available_min_id or 1)
                    # Bots can request channel messages by ID, but cannot call messages.getHistory.
                    for end in range(before, lower, -HISTORY_BATCH):
                        ids = list(range(end - 1, max(lower, end - HISTORY_BATCH) - 1, -1))
                        batch = await self._client.get_messages(peer, ids=ids)
                        for message in batch:
                            entry = history_entry(message, topic_id, visible_since)
                            if entry is not None:
                                entries.append(entry)
                        if len(entries) >= limit:
                            break
            except FloodWaitError as error:
                retry_after = max(1, error.seconds)
                self._history_retry_at = time.monotonic() + retry_after
                log.warning("Telegram paused /briefly history for %ss in group %s (%s, %s messages fetched)",
                            retry_after, chat_id, type(error.request).__name__, len(entries))

        entries.sort(key=lambda entry: entry.id)
        return GroupHistory(entries[-limit:], shared, visible_since, retry_after)

    async def _member_since(self, peer, command_id, author_id):
        if author_id is None:
            raise RestrictedHistory
        member = types.InputPeerUserFromMessage(peer, command_id, author_id)
        try:
            result = await self._client(functions.channels.GetParticipantRequest(peer, member))
        except FloodWaitError:
            raise
        except RPCError as error:
            raise RestrictedHistory from error
        participant = result.participant
        if isinstance(participant, types.ChannelParticipantCreator):
            return None
        joined_at = getattr(participant, "date", None)
        if joined_at is None or getattr(participant, "left", False):
            raise RestrictedHistory
        return joined_at


def history_entry(message, topic_id, visible_since):
    if not isinstance(message, types.Message) or message.out or getattr(message.sender, "bot", False):
        return None
    reply = message.reply_to
    topic = (reply.reply_to_top_id or reply.reply_to_msg_id) if getattr(reply, "forum_topic", False) else None
    if topic != topic_id or (visible_since is not None and message.date <= visible_since):
        return None

    text = (message.message or "").strip()
    if text.startswith("/"):
        return None
    if message.media and not isinstance(message.media, (types.MessageMediaEmpty, types.MessageMediaWebPage)):
        text = f"[медиа] {text}".rstrip()
    if not text:
        return None
    name = utils.get_display_name(message.sender) if message.sender else ""
    return briefly.Entry(message.id, topic, message.sender_id, name or "Участник", message.date,
                         text[:briefly.MAX_TEXT])
