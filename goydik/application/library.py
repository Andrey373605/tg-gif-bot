"""Lazy, chat-scoped GIF library. Only identifiers and descriptions survive restart."""
import asyncio
import logging
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from goydik.application.ports import StateRepository, StorageError
from goydik.domain.gifs import GifStore, MAX_SIZE

log = logging.getLogger(__name__)


@dataclass
class GifLibrary:
    store: StateRepository | None
    gifs: GifStore = field(default_factory=GifStore)
    locks: WeakValueDictionary = field(default_factory=WeakValueDictionary)
    descriptions: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))

    def lock_for(self, *key):
        return self.locks.setdefault(key, asyncio.Lock())

    async def load(self, chat):
        if not self.store or str(chat) in self.gifs.chats:
            return
        async with self.lock_for("load", chat):
            if str(chat) not in self.gifs.chats:
                self.gifs.chats[str(chat)] = await asyncio.to_thread(self.store.animations, chat)

    async def save(self, chat, file_id, uid, size, mime, about=""):
        await self.load(chat)
        async with self.lock_for("write", chat):
            await self._save(chat, file_id, uid, size, mime, about)

    async def _save(self, chat, file_id, uid, size, mime, about):
        old = self.gifs.find(chat, uid)
        about = about or (old and old["about"]) or ""
        if old and old["id"] == file_id and old["about"] == about:
            return
        gif = dict(id=file_id, uid=uid, about=about[:300], size=size, mime=mime)
        if self.store:
            await asyncio.to_thread(self.store.save_animation, chat, gif)
        self.gifs.add(chat, file_id, uid, about[:300], size, mime)

    async def discard(self, chat, uid):
        async with self.lock_for("write", chat):
            self.gifs.remove(chat, uid)
            if self.store:
                try:
                    await asyncio.to_thread(self.store.remove_animation, chat, uid)
                except StorageError:
                    log.warning("Could not evict expired GIF")

    async def describe(self, model, chat, file_id, uid, size, mime, hint, download):
        await self.load(chat)
        async with self.lock_for("describe", chat, uid):
            gif = self.gifs.find(chat, uid)
            if gif and gif["about"]:
                if gif["id"] != file_id:
                    await self.save(chat, file_id, uid, size, mime, gif["about"])
                return gif["about"]
            if size > MAX_SIZE:
                return None
            async with self.descriptions:
                about = await model.describe_gif(await download(file_id), mime, hint)
            async with self.lock_for("write", chat):
                # Respect a manual description or newer file ID supplied during inference.
                current = self.gifs.find(chat, uid)
                if current and current["about"]:
                    return current["about"]
                if gif and not current:
                    return about
                await self._save(chat, current["id"] if current else file_id, uid, size, mime, about)
            return about
