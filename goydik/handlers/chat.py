"""Telegram entry points for private conversations, mentions and media descriptions."""
import asyncio
import logging
import time
import traceback
from dataclasses import dataclass, field

from telegram import Chat, Update
from telegram.error import BadRequest, TelegramError

from goydik.application.chat import ChatService
from goydik.application.ports import GoydikError, Reply, StorageError
from goydik.handlers.memory import MemoryHandlers
from goydik.domain.gifs import MAX_SIZE
from goydik.domain.training import Example
from goydik.handlers.common import GOYDIK_ASLEEP, BasicHandlers, Context, typing
from goydik.handlers.messages import (
    called_on, command_text, describe_message, mentions_bot, question_from, replies_to_goydik, strip_mention,
)

log = logging.getLogger(__name__)
FILE_TIMEOUT = 30  # seconds for Telegram to hand over a file: the default 5 is often too little
PHOTO_MAX_SIDE = 1280  # a bigger size only takes longer to download and describe
GOYDIK_USAGE = "спроси чё-нибудь, бро: /goydik как дела\nили ответь /goydik на сообщение 🍺"
BACKFILL_DELAY = 5
BACKFILL_INTERVAL = 6 * 3600
BACKFILL_SPACING = 2
CALLED_EMPTY = "(тебя просто позвали, ничего не написав)"


async def download_file(bot, file_id):
    file = await bot.get_file(file_id, read_timeout=FILE_TIMEOUT)
    return await file.download_as_bytearray(read_timeout=FILE_TIMEOUT)


@dataclass
class ChatHandlers:
    service: ChatService | None
    basic: BasicHandlers
    settings: MemoryHandlers
    pending_descriptions: set[tuple[int, str]] = field(default_factory=set)

    async def reply_feedback(self, update: Update, context: Context):
        await context.chat_data.reactions.record_reply(self.settings.store, update, context.bot)

    async def reaction(self, update: Update, context: Context):
        event = update.message_reaction
        if event and event.chat.id < 0 and event.user and not event.user.is_bot:
            context.chat_data.humor.react(event.message_id, event.user.id,
                                          {getattr(r, "emoji", None) for r in event.new_reaction}, update.update_id)
        await context.chat_data.reactions.record(self.settings.store, update)

    async def observe_animation(self, update, context):
        msg = update.message
        if not self.service or msg.has_protected_content:
            return
        anim = msg.animation
        try:
            await self.service.library.save(msg.chat_id, anim.file_id, anim.file_unique_id,
                                            anim.file_size or 0, anim.mime_type or "video/mp4")
        except StorageError:
            log.warning("Could not save an incoming animation", exc_info=True)
        if anim.file_size and anim.file_size <= MAX_SIZE:
            gif = self.service.gifs.find(msg.chat_id, anim.file_unique_id)
            if gif:
                self.schedule_description(context, msg.chat_id, gif)

    def schedule_description(self, context, chat, gif):
        key = chat, gif["uid"]
        if gif["about"] or key in self.pending_descriptions or len(self.pending_descriptions) >= 4:
            return
        self.pending_descriptions.add(key)

        async def run():
            try:
                await self.learn(context.bot, chat, gif)
            finally:
                self.pending_descriptions.discard(key)

        context.application.create_task(run())

    async def save_gif(self, update, context):
        msg = update.message
        src = msg.reply_to_message
        target = context.user_data.get("target_chat")
        if not target:
            await msg.reply_text("Сначала выбери группу через /scope.")
            return
        if not self.service:
            await msg.reply_text(GOYDIK_ASLEEP)
            return
        if not src or not src.animation or src.has_protected_content or src.chat_id != msg.chat_id:
            await msg.reply_text("Ответь /gif_save на доступную гифку. Можно добавить описание после команды.")
            return
        anim = src.animation
        hint = " ".join(context.args)[:300]
        try:
            await self.service.library.save(target, anim.file_id, anim.file_unique_id,
                                            anim.file_size or 0, anim.mime_type or "video/mp4", hint)
            gif = self.service.gifs.find(target, anim.file_unique_id)
            if gif and not hint and not gif["about"]:
                await self.learn(context.bot, target, gif)
                gif = self.service.gifs.find(target, anim.file_unique_id)
            if not gif:
                await msg.reply_text("Гифка уже удалена из коллекции.")
                return
            await msg.reply_text("В коллекции — " + (gif["about"] or "без описания. Добавь его через /gif_save текст"))
        except StorageError:
            await msg.reply_text("Не получилось сохранить гифку. Попробуй позже.")

    async def backfill_once(self, bot):
        store = self.service.library.store
        if store is None:
            return
        after = None
        attempted = 0
        while batch := await asyncio.to_thread(store.undescribed_animations, after):
            for chat, gif in batch:
                attempted += 1
                await self.learn(bot, chat, gif, existing=True)
                after = (chat, gif["uid"])
                await asyncio.sleep(BACKFILL_SPACING)
        log.info("gif.backfill attempted=%s pending_writes=%s", attempted, len(self.service.library.pending))

    async def backfill(self, bot):
        await asyncio.sleep(BACKFILL_DELAY)
        while True:
            try:
                await self.backfill_once(bot)
            except StorageError:
                log.warning("Could not read GIF backlog", exc_info=True)
            await asyncio.sleep(BACKFILL_INTERVAL)

    async def learn(self, bot, chat, gif, *, existing=False):
        try:
            await self.service.describe_gif(
                chat, gif["id"], gif["uid"], gif.get("size") or 0, gif.get("mime") or "video/mp4",
                "", lambda file_id: download_file(bot, file_id), existing=existing,
            )
        except (StorageError, GoydikError, TelegramError) as error:
            log.warning("GIF description deferred in chat %s (%s)", chat, type(error).__name__,
                        exc_info=isinstance(error, StorageError))

    async def send_gif(self, msg, reply):
        gif = reply.gif
        for item in (gif, *reply.alternatives):
            try:
                caption = reply.text[:900] if item is gif else ""
                sent = await msg.reply_animation(item["id"], caption=caption or None)
                refreshed = getattr(sent, "animation", None)
                if refreshed and refreshed.file_unique_id == item["uid"] and refreshed.file_id != item["id"]:
                    try:
                        await self.service.library.save(msg.chat_id, refreshed.file_id, item["uid"],
                                                        refreshed.file_size or 0, refreshed.mime_type or "video/mp4")
                    except StorageError:
                        log.warning("Could not refresh GIF reference")
                return sent, item
            except BadRequest as error:
                if not any(term in str(error).lower() for term in ("file_id", "file identifier", "file reference", "file_reference")):
                    log.warning("telegram.fallback action=gif reason=bad_request")
                    break
                log.info("telegram.fallback action=gif reason=expired_reference")
                await self.service.library.discard(msg.chat_id, item["uid"])
            except TelegramError as error:
                log.warning("telegram.fallback action=gif reason=%s", type(error).__name__)
                break
        return None, None

    async def goydik_command(self, update: Update, context: Context):
        started = time.monotonic()
        msg = update.message
        replied = msg.reply_to_message
        mark = await self.media_mark(context, replied) if replied else None
        author, text, note = called_on(msg, command_text(msg), context.bot.username, mark)
        if not text:
            await msg.reply_text(GOYDIK_USAGE)
            return
        await self.talk(msg, text, context, author, note, started=started)

    async def group_goydik(self, update: Update, context: Context):
        """In groups Гойдик answers when the bot is tagged ('@goydik_bot как дела')
        or when someone replies to his message."""
        msg = update.message
        username = context.bot.username
        if not (mentions_bot(msg, username) or replies_to_goydik(msg, username)):
            return  # someone else was tagged or answered
        started = time.monotonic()
        text = strip_mention(msg.text or msg.caption, username)
        mark = await self.media_mark(context, msg)
        if mark:
            # A GIF or picture sent to Гойдик: tell him what's on it, or he says he can't see it
            text = f"{mark} {text}".strip()
        replied = msg.reply_to_message
        replied_mark = await self.media_mark(context, replied) if replied else None
        author, text, note = called_on(msg, text, username, replied_mark)
        # A reply with just a sticker or photo: tell Гойдик what it was
        text = text or describe_message(msg, username)
        # Just "@bot" with nothing else: Гойдик reacts to being called
        await self.talk(msg, text or CALLED_EMPTY, context, author, note, started=started)

    async def private_text(self, update: Update, context: Context):
        msg = update.message
        if self.service is None:
            await self.basic.start(update, context)
            return
        await self.talk(msg, strip_mention(msg.text, context.bot.username) or CALLED_EMPTY, context)

    async def talk(self, msg, text, context, author=None, note=None, *, started=None):
        if self.service is None:
            await msg.reply_text(GOYDIK_ASLEEP)
            return
        memory = context.chat_data.conversation
        question = question_from(msg, context.bot.username, msg.chat.type != Chat.PRIVATE, author, text, note)
        if started is None:
            started = time.monotonic()

        def elapsed():
            return round((time.monotonic() - started) * 1000)

        async def outcome(action):
            # Silence, errors and reactions don't generate a message ID of their own.
            log.info("chat.outcome action=%s elapsed_ms=%s", action, elapsed())
            await self.service.record(msg.chat_id, -msg.message_id, Reply("", action=action, intent=""), elapsed())

        log.info("chat.start message=%s group=%s parent=%s prep_ms=%s", msg.message_id,
                 question.in_group, question.parent is not None, elapsed())
        try:
            async with typing(context.bot, msg.chat_id, question.topic):
                reply = await self.service.answer(memory, question)
        except Exception as error:
            frame = traceback.extract_tb(error.__traceback__)[-1]
            log.warning("chat.failed stage=answer error=%s function=%s line=%s elapsed_ms=%s",
                        type(error).__name__, frame.name, frame.lineno, elapsed())
            try:
                await msg.reply_text(str(error) if isinstance(error, GoydikError)
                                     else "гойдик упал под стол, попробуй чуть позже 😵")
            except TelegramError as send_error:
                log.warning("telegram.failed action=error reason=%s", type(send_error).__name__)
            await outcome("error")
            return
        if reply is None:
            await outcome("silence")
            return
        log.info("chat.ready action=%s intent=%s elapsed_ms=%s", reply.action, reply.intent, elapsed())
        if reply.reaction:
            try:
                reacted = await msg.set_reaction(reply.reaction)
            except TelegramError as error:
                reacted = False
                log.warning("telegram.fallback action=reaction reason=%s", type(error).__name__)
            if reacted:
                actual = Reply("", action="reaction", intent=reply.intent, retried=reply.retried)
                log.info("telegram.sent action=reaction elapsed_ms=%s", elapsed())
                await self.service.delivered(memory, msg.chat_id, question.topic, -msg.message_id, actual, elapsed())
                if reply.memory_candidate and self.basic.admin.private_admin(msg.chat, msg.from_user):
                    await self.settings.suggest(msg, reply.memory_candidate)
                return
        with context.chat_data.reactions.delivery():
            await self.send_reply(msg, context, question, reply, elapsed)

    async def send_reply(self, msg, context, question, reply, elapsed):
        memory = context.chat_data.conversation
        sent = None
        if reply.sticker:
            try:
                sent = await msg.reply_sticker(reply.sticker)
                said = "[стикер]"
            except TelegramError as error:
                log.warning("telegram.fallback action=sticker reason=%s", type(error).__name__)
        elif reply.gif:
            sent, selected = await self.send_gif(msg, reply)
            if sent:
                if selected is not reply.gif:
                    reply = reply._replace(text="", gif=selected)
                said = f"[гифка: {selected['about']}] {reply.text}".strip()
                if not selected["about"] and (selected.get("size") or 0) <= MAX_SIZE:
                    self.schedule_description(context, msg.chat_id, selected)
        if not sent:
            said = reply.text or ("Не получилось отправить гифку. Кинь другую в чат." if reply.gif else "понял")
            try:
                sent = await msg.reply_text(said)
            except TelegramError as error:
                log.warning("telegram.failed action=reply reason=%s elapsed_ms=%s", type(error).__name__, elapsed())
                await self.service.record(msg.chat_id, -msg.message_id, Reply("", action="error", intent=reply.intent),
                                          elapsed())
                return
            if reply.action != "reply":
                reply = Reply(said, intent=reply.intent, retried=reply.retried, memory_candidate=reply.memory_candidate)
        log.info("telegram.sent message=%s action=%s elapsed_ms=%s", sent.message_id, reply.action, elapsed())
        if question.in_group:
            memory.remember(sent.message_id, "Гойдик", said, topic=question.topic, parent=msg.message_id)
        example = None
        source = msg.reply_to_message
        if (question.in_group and question.sender and not msg.sender_chat and not msg.from_user.is_bot
                and not msg.has_protected_content and not msg.forward_origin and not sent.has_protected_content
                and not (source and (source.has_protected_content or source.forward_origin))):
            media = reply.gif["about"] if reply.gif else ""
            if sent.sticker:
                media = sent.sticker.emoji or ""
            example = Example.from_turn(question.sender.telegram_id, question.caller_text,
                                        sent.text or sent.caption or "", media)
            if example is None:
                log.info("db.filter learning_examples reason=sensitive_or_missing_author message=%s", sent.message_id)
        elif question.in_group:
            log.info("db.filter learning_examples reason=protected_forwarded_or_sender message=%s", sent.message_id)
        await self.service.delivered(memory, msg.chat_id, question.topic, sent.message_id, reply, elapsed(), example)
        if reply.memory_candidate and self.basic.admin.private_admin(msg.chat, msg.from_user):
            await self.settings.suggest(msg, reply.memory_candidate)

    async def media_mark(self, context, msg):
        if self.service is None or not (msg.animation or msg.photo):
            return None

        async def download(file_id):
            return await download_file(context.bot, file_id)

        kind = "гифка" if msg.animation else "фото"
        try:
            if anim := msg.animation:
                if msg.has_protected_content or msg.chat.type == Chat.PRIVATE:
                    return "[гифка]"
                hint = ""
                about = await self.service.describe_gif(
                    msg.chat_id, anim.file_id, anim.file_unique_id, anim.file_size or 0,
                    anim.mime_type or "video/mp4", hint, download,
                )
            else:
                if msg.has_protected_content or msg.chat.type == Chat.PRIVATE:
                    return "[фото]"
                sizes = [p for p in msg.photo if max(p.width, p.height) <= PHOTO_MAX_SIDE]
                photo = sizes[-1] if sizes else msg.photo[0]
                about = await self.service.describe_photo(
                    msg.chat_id, photo.file_id, photo.file_unique_id, msg.caption or "", download,
                )
        except Exception as error:
            log.warning("media.description kind=%s error=%s", kind, type(error).__name__)
            about = None
        if not about:
            return f"[{kind}]"
        context.chat_data.conversation.describe(msg.message_id, kind, about)
        return f"[{kind}: {about}]"
