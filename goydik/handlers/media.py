"""Telegram media commands and bounded background processing."""
import asyncio
import hashlib
import logging
import tempfile
from functools import wraps
from pathlib import Path

from telegram import Chat, InputFile, MessageEntity, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest

from goydik.application.cache import MediaIndex
from goydik.application.media import MediaService, PreparedMedia
from goydik.application.ports import AnimationTooLarge, LinkError
from goydik.handlers.common import Context

log = logging.getLogger(__name__)

MAX_DOWNLOAD = 20 * 1024 * 1024  # Bot API can't download larger files
MAX_GIF = 50 * 1024 * 1024  # Bot API upload limit
MAX_JOBS = 4  # one running and up to three waiting, before any downloads
TOO_MANY_FRAMES = "Слишком много кадров для обработки. Попробуй анимацию покороче или поменьше."
GIF_USAGE = (
    "Ответь командой /gif на сообщение с картинкой, видео, стикером или ссылкой, "
    "или напиши /gif ссылка"
)


class MediaQueue:
    """Keep downloads and encoders out of PTB's limited update slots."""

    def __init__(self):
        self._worker = asyncio.Lock()
        self._pending = 0

    def wrap(self, handler, *, silent=False):
        @wraps(handler)
        async def submit(update, context):
            if self._pending >= MAX_JOBS:
                if not silent:
                    await update.message.reply_text("Очередь обработки медиа заполнена. Попробуй чуть позже.")
                return
            # No await between checking capacity and reserving the slot.
            self._pending += 1
            context.application.create_task(self._run(handler, update, context), update=update)

        return submit

    async def _run(self, handler, update, context):
        try:
            async with self._worker:
                await handler(update, context)
        finally:
            self._pending -= 1


def pick_file(msg):
    """Return (file object with file_id/file_size, suffix) for the media in msg."""
    if msg.photo:
        return msg.photo[-1], ".jpg"
    if msg.animation:
        return msg.animation, ".mp4"
    if msg.video:
        return msg.video, ".mp4"
    if msg.video_note:
        return msg.video_note, ".mp4"
    if msg.sticker:
        if msg.sticker.is_animated:
            return None, None  # .tgs (Lottie) isn't supported
        return msg.sticker, ".webm" if msg.sticker.is_video else ".webp"
    if msg.document:
        name = msg.document.file_name or "file"
        return msg.document, Path(name).suffix or ".bin"
    return None, None


def find_url(msg):
    for ent, text in list(msg.parse_entities().items()) + list(msg.parse_caption_entities().items()):
        if ent.type == MessageEntity.TEXT_LINK:
            return ent.url
        if ent.type == MessageEntity.URL:
            return text
    return None


async def send_result(msg, result: PreparedMedia):
    path = result.path
    if result.animation and path.stat().st_size > MAX_GIF:
        await msg.reply_text("Гифка вышла больше 50 МБ, попробуй файл покороче или поменьше.")
        return
    with path.open("rb") as file:
        name = path.name if result.animation else "video.mp4"
        upload = InputFile(file, filename=name, read_file_handle=False)
        if result.animation:
            return await msg.reply_animation(upload, write_timeout=120)
        return await msg.reply_video(upload, supports_streaming=True, write_timeout=120)


class MediaHandlers:
    def __init__(self, service: MediaService, index: MediaIndex | None = None):
        self.service = service
        self.index = index or MediaIndex()

    async def convert_and_reply(self, msg, src, tmp):
        try:
            result = await self.service.gif(src, tmp)
        except AnimationTooLarge:
            await msg.reply_text(TOO_MANY_FRAMES)
            return
        except Exception:
            log.exception("conversion failed")
            await msg.reply_text("Не получилось сконвертировать этот файл 😿")
            return

        return await send_result(msg, result)

    async def gif_from_media(self, msg, media, suffix, context, *, cacheable=True):
        """Convert `media` and reply to `msg` (they may be different messages, e.g. /gif as a reply)."""
        if media.file_size and media.file_size > MAX_DOWNLOAD:
            await msg.reply_text("Файл больше 20 МБ: боты не могут скачивать такие файлы.")
            return

        key = msg.chat_id, "converted", media.file_unique_id
        saved = await self.index.get(*key) if cacheable else None
        if saved:
            try:
                await msg.reply_animation(saved[0])
            except BadRequest as error:
                if not any(term in str(error).lower() for term in ("file_id", "file identifier", "file reference",
                                                                   "file_reference", "expired")):
                    raise
                await self.index.evict(*key)
            else:
                return

        await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # Name the GIF by content so Telegram shows a sensible file name
            name = hashlib.md5(media.file_unique_id.encode()).hexdigest()[:8]
            src = tmp / f"gif_{name}{suffix}"
            tg_file = await context.bot.get_file(media.file_id)
            await tg_file.download_to_drive(src)
            sent = await self.convert_and_reply(msg, src, tmp)
            if cacheable and sent and sent.animation:
                await self.index.put(*key, sent.animation.file_id)

    async def from_link(self, msg, url, *, as_gif=False, allow_image=False, automatic_group=False):
        if as_gif:
            await msg.get_bot().send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                result = await self.service.from_link(url, Path(tmp), as_gif=as_gif, allow_image=allow_image)
            except LinkError as error:
                if not automatic_group:
                    await msg.reply_text(str(error))
                return
            except AnimationTooLarge:
                await msg.reply_text(TOO_MANY_FRAMES)
                return
            except Exception:
                log.exception("link processing failed")
                if not automatic_group:
                    await msg.reply_text("Не получилось обработать файл по этой ссылке 😿")
                return
            await send_result(msg, result)

    async def handle_media(self, update: Update, context: Context):
        msg = update.message
        media, suffix = pick_file(msg)
        if media is None:
            await msg.reply_text("Этот формат не поддерживается (анимированные стикеры .tgs пока не умею).")
            return
        await self.gif_from_media(msg, media, suffix, context, cacheable=not msg.has_protected_content)

    async def handle_link(self, update: Update, context: Context):
        msg = update.message
        url = find_url(msg)
        if url:
            private = msg.chat.type == Chat.PRIVATE
            await self.from_link(msg, url, allow_image=private, automatic_group=not private)

    async def video_command(self, update: Update, context: Context):
        msg = update.message
        url = find_url(msg)
        if not url and msg.reply_to_message:
            url = find_url(msg.reply_to_message)
        if not url:
            await msg.reply_text("Напиши /video ссылка или ответь /video на сообщение со ссылкой.")
            return
        await self.from_link(msg, url)

    async def gif_command(self, update: Update, context: Context):
        msg = update.message
        url = find_url(msg)  # /gif <link>
        if url:
            await self.from_link(msg, url, as_gif=True)
            return

        src = msg.reply_to_message
        if src:
            media, suffix = pick_file(src)
            if media:
                await self.gif_from_media(msg, media, suffix, context,
                                          cacheable=not src.has_protected_content and not msg.has_protected_content)
                return
            url = find_url(src)
            if url:
                await self.from_link(msg, url, as_gif=True)
                return
            if src.sticker:
                await msg.reply_text("Анимированные стикеры .tgs пока не умею 😿")
                return
        await msg.reply_text(GIF_USAGE)
