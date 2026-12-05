"""Keep GIFs described on request in memory so Гойдик can reuse them in replies."""
import asyncio

PER_CHAT = 150  # GIFs kept per chat, the oldest go first
IN_PROMPT = 60  # the newest ones Гойдик chooses from: each costs prompt tokens
MAX_SIZE = 8 * 1024 * 1024  # bigger files aren't worth downloading for a description


class GifStore:
    def __init__(self):
        self.chats = {}  # str(chat_id) -> [{"id": file_id, "uid": file_unique_id, "about"}]
        # One description at a time: a batch of GIFs would hit the per-minute quota
        self.describing = asyncio.Lock()

    def find(self, chat_id, uid):
        return next((g for g in self.chats.get(str(chat_id), []) if g["uid"] == uid), None)

    def add(self, chat_id, file_id, uid, about):
        gifs = self.chats.setdefault(str(chat_id), [])
        gifs.append({"id": file_id, "uid": uid, "about": about})
        del gifs[:-PER_CHAT]

    def choices(self, chat_id):
        return self.chats.get(str(chat_id), [])[-IN_PROMPT:]

STORE = GifStore()
