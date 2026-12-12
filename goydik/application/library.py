"""Lazy, chat-scoped GIF library. Only identifiers and descriptions survive restart."""
import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from goydik.application.ports import StateRepository, StorageError
from goydik.domain.gifs import GifStore, MAX_SIZE

log = logging.getLogger(__name__)
WRITE_RETRY_DELAYS = (0, 0.5, 2)
PENDING_LIMIT = 64
REFRESH_SECONDS = 30


@dataclass
class GifLibrary:
    store: StateRepository | None
    gifs: GifStore = field(default_factory=GifStore)
    locks: WeakValueDictionary = field(default_factory=WeakValueDictionary)
    descriptions: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    loaded_at: dict[int, float] = field(default_factory=dict)
    pending: OrderedDict[tuple[int, str], str] = field(default_factory=OrderedDict)

    def lock_for(self, *key):
        return self.locks.setdefault(key, asyncio.Lock())

    async def load(self, chat, *, refresh=False):
        if not self.store:
            return

        def needed():
            if str(chat) not in self.gifs.chats:
                return True
            return refresh and chat in self.loaded_at and time.monotonic() - self.loaded_at[chat] >= REFRESH_SECONDS

        if needed():
            # Serialize refreshes with saves so a stale read cannot replace a newer file ID.
            async with self.lock_for("write", chat):
                if needed():
                    self.gifs.chats[str(chat)] = await asyncio.to_thread(self.store.animations, chat)
                    self.loaded_at[chat] = time.monotonic()

    async def save(self, chat, file_id, uid, size, mime, about=""):
        await self.load(chat)
        async with self.lock_for("write", chat):
            await self._save(chat, file_id, uid, size, mime, about)

    def _remember(self, chat, gif):
        if gif["about"]:
            self.pending.pop((chat, gif["uid"]), None)
        self.gifs.add(chat, gif["id"], gif["uid"], gif["about"], gif["size"], gif["mime"])

    async def _save(self, chat, file_id, uid, size, mime, about):
        old = self.gifs.find(chat, uid)
        if old and old["id"] == file_id and (not about or old["about"] == about):
            return
        gif = dict(id=file_id, uid=uid, about=about[:300], size=size, mime=mime)
        if self.store:
            gif = await asyncio.to_thread(self.store.save_animation, chat, gif)
        elif old and not about:
            gif["about"] = old["about"]
        self._remember(chat, gif)

    async def _persist_description(self, chat, gif, was_stored):
        uid = gif["uid"]
        for attempt, delay in enumerate(WRITE_RETRY_DELAYS, 1):
            if delay:
                await asyncio.sleep(delay)
            async with self.lock_for("write", chat):
                current = self.gifs.find(chat, uid)
                if current and current["about"]:
                    return current["about"]
                if was_stored and not current:
                    return gif["about"]
                try:
                    if not self.store:
                        saved = {**(current or gif), "about": gif["about"]}
                    elif current:
                        saved = await asyncio.to_thread(self.store.fill_animation, chat, uid, gif["about"])
                    else:
                        saved = await asyncio.to_thread(self.store.save_animation, chat, gif, generated=True)
                except StorageError:
                    if attempt < len(WRITE_RETRY_DELAYS):
                        log.info("Retrying GIF description write after attempt %s", attempt)
                        continue
                    self.pending[chat, uid] = gif["about"]
                    self.pending.move_to_end((chat, uid))
                    if len(self.pending) > PENDING_LIMIT:
                        self.pending.popitem(last=False)
                    log.warning("GIF description cached for later persistence after %s attempts", attempt, exc_info=True)
                    return gif["about"]
                if saved is None:
                    self.gifs.remove(chat, uid)
                    self.pending.pop((chat, uid), None)
                    return gif["about"]
                self._remember(chat, saved)
                return saved["about"]

    async def discard(self, chat, uid):
        async with self.lock_for("write", chat):
            self.pending.pop((chat, uid), None)
            self.gifs.remove(chat, uid)
            if self.store:
                try:
                    await asyncio.to_thread(self.store.remove_animation, chat, uid)
                except StorageError:
                    log.warning("Could not evict expired GIF")

    async def describe(self, model, chat, file_id, uid, size, mime, hint, download, *, existing=False):
        await self.load(chat)
        async with self.lock_for("describe", chat, uid):
            gif = self.gifs.find(chat, uid)
            if existing:
                if not gif:
                    return None
                file_id, size, mime = gif["id"], gif["size"] or 0, gif["mime"] or "video/mp4"
            if gif and gif["about"]:
                if gif["id"] != file_id:
                    await self.save(chat, file_id, uid, size, mime)
                    gif = self.gifs.find(chat, uid) or gif
                return gif["about"]
            if size > MAX_SIZE:
                return None
            about = self.pending.get((chat, uid))
            if not about:
                async with self.descriptions:
                    data = await download(file_id)
                    if len(data) > MAX_SIZE:
                        return None
                    if data.startswith((b"GIF87a", b"GIF89a")):
                        mime = "image/gif"
                    elif data[4:8] == b"ftyp":
                        mime = "video/mp4"
                    about = await model.describe_gif(data, mime, hint)
            candidate = dict(id=file_id, uid=uid, about=about[:300], size=size, mime=mime)
            return await self._persist_description(chat, candidate, gif is not None)
