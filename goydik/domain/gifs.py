"""Keep GIFs described on request in memory so Гойдик can reuse them in replies."""

PER_CHAT = 150  # GIFs kept per chat, the oldest go first
IN_PROMPT = 60  # the newest ones Гойдик chooses from: each costs prompt tokens
MAX_SIZE = 8 * 1024 * 1024  # bigger files aren't worth downloading for a description


class GifStore:
    def __init__(self):
        self.chats = {}  # str(chat_id) -> [{"id": file_id, "uid": file_unique_id, "about"}]

    def find(self, chat_id, uid):
        return next((g for g in self.chats.get(str(chat_id), []) if g["uid"] == uid), None)

    def remove(self, chat_id, uid):
        gifs = self.chats.get(str(chat_id), [])
        gifs[:] = [gif for gif in gifs if gif["uid"] != uid]

    def add(self, chat_id, file_id, uid, about, size=0, mime="video/mp4"):
        self.remove(chat_id, uid)
        gifs = self.chats.setdefault(str(chat_id), [])
        gifs.append({"id": file_id, "uid": uid, "about": about, "size": size, "mime": mime})
        del gifs[:-PER_CHAT]
        return gifs[-1]

    def choices(self, chat_id):
        return self.chats.get(str(chat_id), [])[-IN_PROMPT:]
