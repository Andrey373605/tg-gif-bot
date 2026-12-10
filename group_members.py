"""Fetch live Telegram group rosters over MTProto."""

import asyncio
import logging
import os

from telethon import TelegramClient, types, utils
from telethon.sessions import MemorySession


log = logging.getLogger(__name__)


class IncompleteGroupRoster(Exception):
    """Telegram returned fewer participants than the group member count."""


class GroupPeerUnavailable(Exception):
    """Telethon could not resolve the Bot API chat ID to an MTProto peer."""


class TelegramGroupRoster:
    def __init__(self, token, api_id, api_hash):
        self._token = token
        self._client = TelegramClient(
            MemorySession(), api_id, api_hash, receive_updates=False,
            connection_retries=1, request_retries=1, flood_sleep_threshold=0,
        )
        self._connect_lock = asyncio.Lock()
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

    async def members(self, chat_id, expected_count):
        async with asyncio.timeout(20):
            async with self._connect_lock:
                if not self._authorized or not self._client.is_connected():
                    await self._client.start(bot_token=self._token)
                    self._authorized = True
            try:
                # Resolve the chat first so Telethon can fetch and cache the supergroup's access hash.
                peer = await self._client.get_input_entity(chat_id)
            except ValueError as error:
                raise GroupPeerUnavailable from error
            users = await self._client.get_participants(peer)
        if len(users) < expected_count:
            raise IncompleteGroupRoster
        return [(user.id, utils.get_display_name(user).strip() or str(user.id))
                for user in users if isinstance(user, types.User) and not user.bot and not user.deleted]
