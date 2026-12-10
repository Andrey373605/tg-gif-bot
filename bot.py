#!/usr/bin/env python3
"""Telegram bot: send a video link to get the video, or make GIFs from media.
Plain text goes to Гойдик (Gemini).

In groups the bot responds to standalone video links, mentions, replies and commands.

Env:
    BOT_TOKEN       token from @BotFather (required)
    WEBHOOK_URL     public https URL of the service -> webhook mode
                    (on Render it's taken from RENDER_EXTERNAL_URL automatically);
                    if empty, the bot runs in polling mode (for local runs)
    PORT            port for webhook mode (Render sets it)
    ADMIN_CHAT_ID   chat or channel id that receives /inc reports (send /id there to learn it)
    JOKE_ADMIN_CHAT_ID  chat for joke commands, defaults to ADMIN_CHAT_ID
    GOYDIK_DB_PATH   path to the SQLite joke database
    TURSO_DATABASE_URL and TURSO_AUTH_TOKEN  enable the remote joke database
    TELEGRAM_API_ID and TELEGRAM_API_HASH    enable live group rosters for /all
    GEMINI_API_KEY  enables Гойдик, see goydik.py
"""
import asyncio
import hashlib
import logging
import os
import re
import secrets
import tempfile
import time
from collections import deque
from html import escape
from pathlib import Path

from telegram import BotCommand, Chat, MessageEntity, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)
from telethon.errors import ChannelInvalidError, ChannelPrivateError, ChatAdminRequiredError, RPCError

import briefly
import goydik
import joke_admin
import joke_menu
from gifs import MAX_SIZE as MAX_GIF_TO_LEARN, STORE as GIFS
from group_members import GroupPeerUnavailable, IncompleteGroupRoster, RestrictedHistory, TelegramGroupRoster
from jokes import Identity, store_from_env, username_key
from links import LinkError, download, is_image, prepare_video
from tg_gif import convert

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

MAX_DOWNLOAD = 20 * 1024 * 1024  # Bot API can't download larger files
MAX_GIF = 50 * 1024 * 1024  # Bot API upload limit
INC_COOLDOWN = 60  # seconds between reports from one user, so nobody can flood the admin
TAG_ALL = re.compile(r"(?<![\w@])@all(?![\w@])", re.IGNORECASE)
MENTIONS_PER_MESSAGE = 30

HELP = (
    "📹 Кинь ссылку на видео отдельным сообщением, и я пришлю ролик в этот чат. "
    "Можно также написать /video ссылка или ответить /video на сообщение со ссылкой.\n\n"
    "🎞 Гифки. В личке кинь картинку, GIF, видео, стикер или ссылку на картинку, "
    "а я верну гифку, которую можно сохранить в «Мои GIF». Из видео беру первые 20 секунд.\n\n"
    "🍺 Гойдик. Просто напиши мне что-нибудь, и ответит Гойдик, свой пацан, который всех подъёбывает.\n\n"
    # {username} is filled from Telegram, so the text follows the bot whatever it's called
    "В групповых чатах отметь меня (@{username} вопрос), и ответит Гойдик. "
    "Если отметить меня в ответ на чьё-то сообщение, Гойдик его прокомментирует. "
    "А чтобы продолжить разговор, просто ответь на сообщение Гойдика.\n"
    "Остальное в группах — командами:\n"
    "/all или @all — отметить участников группы\n"
    "/briefly — догнать переписку. Можно ответить на первое пропущенное сообщение или написать /briefly 100\n"
    "/gif — ответь этой командой на картинку, видео или ссылку, или напиши /gif ссылка\n"
    "/goydik вопрос — тоже спросить Гойдика\n"
    "/inc описание — сообщить о проблеме с ботом"
)
GIF_USAGE = (
    "Ответь командой /gif на сообщение с картинкой, видео, стикером или ссылкой, "
    "или напиши /gif ссылка"
)
GOYDIK_USAGE = "спроси чё-нибудь, бро: /goydik как дела\nили ответь /goydik на сообщение 🍺"
GOYDIK_ASLEEP = "Гойдик сейчас спит 😴 (не настроен ключ Gemini)"
INC_USAGE = (
    "Опиши проблему после команды, например:\n"
    "/inc кинул ссылку на пин, бот ответил ошибкой\n\n"
    "Можно ответить командой /inc на сообщение, с которым что-то не так: я перешлю и его."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = None
    if update.effective_chat.type == Chat.PRIVATE and await joke_admin.can_manage(update, context):
        keyboard = joke_menu.entry_keyboard()
    await update.message.reply_text(HELP.format(username=context.bot.username), reply_markup=keyboard)


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # effective_message: in a channel the command arrives as channel_post, not message
    await update.effective_message.reply_text(f"chat id этого чата: {update.effective_chat.id}")


# --- GIFs -----------------------------------------------------------------------------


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


async def convert_and_reply(msg, src, tmp):
    try:
        dst = await asyncio.to_thread(convert, src, tmp, 2, 480, 10)
    except Exception:
        log.exception("conversion failed")
        await msg.reply_text("Не получилось сконвертировать этот файл 😿")
        return

    if dst.stat().st_size > MAX_GIF:
        await msg.reply_text("Гифка вышла больше 50 МБ, попробуй файл покороче или поменьше.")
        return
    with dst.open("rb") as f:
        await msg.reply_animation(f, filename=dst.name)


async def gif_from_media(msg, media, suffix, context):
    """Convert `media` and reply to `msg` (they may be different messages, e.g. /gif as a reply)."""
    if media.file_size and media.file_size > MAX_DOWNLOAD:
        await msg.reply_text("Файл больше 20 МБ: боты не могут скачивать такие файлы.")
        return

    await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # Name the GIF by content so Telegram shows a sensible file name
        name = hashlib.md5(media.file_unique_id.encode()).hexdigest()[:8]
        src = tmp / f"gif_{name}{suffix}"
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(src)
        await convert_and_reply(msg, src, tmp)


async def gif_from_url(msg, url, context):
    if "://" not in url:
        url = "https://" + url

    await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        try:
            src = await asyncio.to_thread(download, url, tmp)
        except LinkError as e:
            await msg.reply_text(str(e))
            return
        except Exception:
            log.exception("link download failed: %s", url)
            await msg.reply_text("Не получилось скачать по этой ссылке 😿")
            return
        name = hashlib.md5(url.encode()).hexdigest()[:8]
        src = src.rename(tmp / f"gif_{name}{src.suffix}")
        await convert_and_reply(msg, src, tmp)


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    media, suffix = pick_file(msg)
    if media is None:
        await msg.reply_text("Этот формат не поддерживается (анимированные стикеры .tgs пока не умею).")
        return
    await gif_from_media(msg, media, suffix, context)


async def video_from_url(msg, url, *, allow_image=False, automatic_group=False):
    if "://" not in url:
        url = "https://" + url

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        try:
            src = await asyncio.to_thread(
                download, url, tmp, prefer_video=True, video_only=not allow_image,
            )
            if is_image(src):
                await convert_and_reply(msg, src, tmp)
                return
            video = await asyncio.to_thread(prepare_video, src)
        except LinkError as e:
            if not automatic_group:
                await msg.reply_text(str(e))
            return
        except Exception:
            log.exception("video link processing failed")
            if not automatic_group:
                await msg.reply_text("Не получилось скачать видео по этой ссылке 😿")
            return

        with video.open("rb") as f:
            await msg.reply_video(f, filename="video.mp4", supports_streaming=True, write_timeout=120)


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    url = find_url(msg)
    if url:
        private = msg.chat.type == Chat.PRIVATE
        await video_from_url(msg, url, allow_image=private, automatic_group=not private)


async def video_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    url = find_url(msg)
    if not url and msg.reply_to_message:
        url = find_url(msg.reply_to_message)
    if not url:
        await msg.reply_text("Напиши /video ссылка или ответь /video на сообщение со ссылкой.")
        return
    await video_from_url(msg, url)


async def gif_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    url = find_url(msg)  # /gif <link>
    if url:
        await gif_from_url(msg, url, context)
        return

    src = msg.reply_to_message
    if src:
        media, suffix = pick_file(src)
        if media:
            await gif_from_media(msg, media, suffix, context)
            return
        url = find_url(src)
        if url:
            await gif_from_url(msg, url, context)
            return
        if src.sticker:
            await msg.reply_text("Анимированные стикеры .tgs пока не умею 😿")
            return
    await msg.reply_text(GIF_USAGE)


# --- Гойдик ---------------------------------------------------------------------------


def command_text(msg):
    """Text after the command: '/goydik@bot как дела' -> 'как дела' (keeps line breaks)."""
    parts = (msg.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


RECENT_LIMIT = 30  # group messages kept as context for Гойдик
RECENT_MAX_CHARS = 500

MEDIA_MARKS = [
    ("photo", "[фото]"), ("video", "[видео]"), ("animation", "[гифка]"), ("video_note", "[кружок]"),
    ("voice", "[голосовое]"), ("audio", "[музыка]"), ("document", "[файл]"), ("poll", "[опрос]"),
]


def display_name(user):
    """'Артём Стажер (@Blaugranass)': people.txt finds people in its dossier by name or username."""
    if user is None:
        return "кто-то"
    return f"{user.full_name} (@{user.username})" if user.username else user.full_name


def remember(chat_data, message_id, who, text):
    recent = chat_data.setdefault("recent", deque(maxlen=RECENT_LIMIT))
    recent.append({"id": message_id, "who": who, "text": text[:RECENT_MAX_CHARS]})


def forget(chat_data, message_id):
    recent = chat_data.get("recent")
    if recent:
        for entry in [e for e in recent if e["id"] == message_id]:
            recent.remove(entry)


def describe_message(msg, username):
    """One line of text for the context log: text, caption and a mark for media."""
    parts = [mark for attr, mark in MEDIA_MARKS if getattr(msg, attr)]
    if msg.animation and "[файл]" in parts:
        parts.remove("[файл]")  # Telegram sets a GIF's document too
    if msg.sticker:
        parts.append(f"[стикер {msg.sticker.emoji or ''}]".replace(" ]", "]"))
    text = strip_mention(msg.text or msg.caption, username)
    if text:
        parts.append(text)
    return " ".join(parts)


async def tag_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    live_roster = context.bot_data["live_group_roster"]
    if live_roster is None:
        await msg.reply_text("Для /all администратору бота нужно настроить Telegram MTProto.")
        return
    try:
        member_count = await context.bot.get_chat_member_count(msg.chat_id)
        members = await live_roster.members(msg.chat_id, member_count)
    except (ChatAdminRequiredError, IncompleteGroupRoster):
        await msg.reply_text("Telegram не дал полный список участников. Проверь мои права в группе и повтори /all.")
        return
    except (GroupPeerUnavailable, ChannelInvalidError, ChannelPrivateError) as error:
        log.warning("Could not access MTProto group %s (%s)", msg.chat_id, type(error).__name__)
        await msg.reply_text("Telegram не дал открыть эту группу через MTProto. Проверь, что я в группе, и повтори /all.")
        return
    except (OSError, RPCError, TelegramError) as error:
        log.warning("Could not load group roster for %s (%s)", msg.chat_id, type(error).__name__)
        await msg.reply_text("Не удалось получить список участников из Telegram. Попробуй /all позже.")
        return
    if not members:
        await msg.reply_text("Пока некого отметить в этой группе.")
        return
    mentions = [f'<a href="tg://user?id={user_id}">{escape(name[:48])}</a>' for user_id, name in members]
    for start in range(0, len(mentions), MENTIONS_PER_MESSAGE):
        text = " ".join(mentions[start:start + MENTIONS_PER_MESSAGE])
        try:
            await msg.reply_text(text, parse_mode=ParseMode.HTML)
        except RetryAfter as error:
            await asyncio.sleep(error.retry_after)
            await msg.reply_text(text, parse_mode=ParseMode.HTML)


async def record_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Keep group conversation context and the messages available to /briefly.
    Needs privacy mode off in @BotFather, otherwise Telegram sends only commands and tags."""
    msg = update.effective_message
    edited = update.edited_message is not None
    line = "" if (msg.text or "").startswith("/") else describe_message(msg, context.bot.username)
    history = context.chat_data.get("briefly")
    if history is None and line and not edited and goydik.enabled():
        history = context.chat_data["briefly"] = briefly.History()
    if history is not None:
        sender = msg.from_user
        author_id = sender.id if sender and not msg.sender_chat else None
        author = sender.full_name if sender else "Участник"
        if msg.sender_chat:
            author = msg.sender_chat.title or "Участник"
        history.record(briefly.Entry(
            msg.message_id, topic_id(msg), author_id, author, msg.date, line[:briefly.MAX_TEXT],
        ), edited=edited)
    if edited or not line:
        return
    who = display_name(msg.from_user)
    replied = msg.reply_to_message
    if replied and replied.from_user:
        # "Вася → Лена": names can't be declined automatically, an arrow reads fine
        target = "Гойдик" if replied.from_user.username == context.bot.username else replied.from_user.full_name
        who = f"{who} → {target}"
    remember(context.chat_data, msg.message_id, who, line)


def topic_id(msg):
    return msg.message_thread_id if msg.is_topic_message and msg.message_thread_id != 1 else None


async def briefly_entries(msg, context, history, *, topic, author_id, count, start_at):
    scope = dict(topic_id=topic, author_id=author_id, before=msg.message_id,
                 now=msg.date, start_at=start_at, count=count)
    async with history.backfill_lock:
        entries = history.select(**scope)
        if topic in history.backfilled_topics or (count is not None and len(entries) >= count):
            return entries, ""
        live_roster = context.bot_data["live_group_roster"]
        if msg.chat.type != Chat.SUPERGROUP:
            return entries, "" if entries else "Telegram выдаёт старую переписку через эту команду в супергруппах."
        if live_roster is None:
            return entries, "" if entries else "Для загрузки истории нужны ключи Telegram, которые используются для /all."

        try:
            result = await live_roster.recent_messages(
                msg.chat_id, topic_id=topic, before=msg.message_id, start_at=start_at, author_id=author_id,
                limit=count or briefly.MAX_MESSAGES,
            )
        except RestrictedHistory:
            return entries, "Telegram ограничивает доступ к истории. Ответь /briefly на первое пропущенное сообщение."
        except (GroupPeerUnavailable, OSError, RPCError) as error:
            log.warning("Could not load /briefly history for %s (%s)", msg.chat_id, type(error).__name__)
            return entries, "Мне не удалось загрузить историю из Telegram."

        entries = history.select(**scope, fetched=result.entries, visible_since=result.visible_since)
        if result.shared and result.entries:
            for entry in result.entries:
                if entry.id not in history.messages:
                    history.record(entry)
            if (start_at is None and count is None and not result.retry_after
                    and any(entry.topic_id == topic for entry in history.messages.values())):
                history.backfilled_topics.add(topic)
        if result.retry_after:
            seconds = result.retry_after
            wait = f"{seconds} сек" if seconds < 60 else f"{(seconds + 59) // 60} мин"
            return entries, f"Telegram временно ограничил загрузку истории. Попробуй снова через {wait}."
        if not result.entries and not entries:
            return entries, "Telegram не вернул сообщений за этот промежуток."
        return entries, ""


async def briefly_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg.chat.type == Chat.PRIVATE:
        await msg.reply_text("Напиши /briefly в группе, где нужна сводка.")
        return
    count = None
    if context.args:
        arg = context.args[0]
        if len(context.args) == 1 and re.fullmatch(r"[0-9]{1,3}", arg):
            count = int(arg)
        if count is None or not 1 <= count <= briefly.MAX_MESSAGES:
            await msg.reply_text(f"Укажи число от 1 до {briefly.MAX_MESSAGES}, например /briefly 100.")
            return
    if not goydik.enabled():
        await msg.reply_text(GOYDIK_ASLEEP)
        return
    history = context.chat_data.get("briefly")
    if history is None:
        history = context.chat_data["briefly"] = briefly.History()

    topic = topic_id(msg)
    author_id = msg.from_user.id if msg.from_user and not msg.sender_chat else None
    key = (topic, author_id)
    if key in history.in_progress:
        await msg.reply_text("Твой пересказ ещё готовится.")
        return

    replied = msg.reply_to_message
    start_at = None
    if count is None and replied and replied.chat_id == msg.chat_id and topic_id(replied) == topic:
        start_at = replied.message_id

    history.in_progress.add(key)
    typing = asyncio.create_task(keep_typing(context.bot, msg.chat_id, topic))
    try:
        entries, notice = await briefly_entries(msg, context, history, topic=topic, author_id=author_id,
                                               count=count, start_at=start_at)
        if not entries:
            await msg.reply_text(notice or "В этом промежутке новых сообщений пока нет.")
            return

        try:
            summary = await goydik.summarize([(entry.author, entry.text) for entry in entries])
        except goydik.GoydikError:
            summary = None
        except Exception:
            log.exception("briefly failed")
            summary = None
        if summary:
            if count is not None and len(entries) < count:
                heading = f"Кратко по переписке ({len(entries)} из {count} запрошенных сообщений)"
            else:
                heading = f"Кратко по переписке ({len(entries)} сообщ.)"
            if entries[-1].date < msg.date - briefly.FIRST_LOOKBACK:
                heading += "\nПоследнее сообщение в пересказе было больше суток назад."
            if notice:
                heading += f"\n{notice} В сводке только уже полученные сообщения."
            await msg.reply_text(f"{heading}\n\n{summary}")
            if author_id is not None and count is None and not notice:
                history.mark_summarized(key, entries[-1].id)
        else:
            await msg.reply_text("Не получилось сделать пересказ. Попробуй /briefly позже.")
    finally:
        typing.cancel()
        history.in_progress.discard(key)


FILE_TIMEOUT = 30  # seconds for Telegram to hand over a file: the default 5 is often too little


async def gif_about(bot, chat_id, anim, caption=None):
    """What's on a GIF: from the collection, or asked from Gemini now and remembered.
    None if it couldn't be described."""
    gif = GIFS.find(chat_id, anim.file_unique_id)
    if gif:
        return gif["about"]
    if (anim.file_size or 0) > MAX_GIF_TO_LEARN or not goydik.enabled():
        return None
    async with GIFS.describing:
        # Another request may have described this GIF while this one waited.
        gif = GIFS.find(chat_id, anim.file_unique_id)
        if gif:
            return gif["about"]
        hint = " ".join(filter(None, [caption, anim.file_name]))
        try:
            tg_file = await bot.get_file(anim.file_id, read_timeout=FILE_TIMEOUT)
            data = await tg_file.download_as_bytearray(read_timeout=FILE_TIMEOUT)
            about = await goydik.describe_gif(bytes(data), anim.mime_type or "video/mp4", hint)
        except Exception:
            log.warning("couldn't describe a GIF", exc_info=True)
            return None
        GIFS.add(chat_id, anim.file_id, anim.file_unique_id, about)
    return about


PHOTO_MAX_SIDE = 1280  # a bigger size only takes longer to download and describe
PHOTO_CACHE = {}  # file_unique_id -> description, so a picture tagged twice is described once
PHOTO_CACHE_SIZE = 300


async def photo_about(bot, sizes, caption=None):
    """What's on a picture (`sizes`: its PhotoSize list); None if it couldn't be described.
    Only pictures Гойдик is called on get here, not every photo in the group."""
    photo = ([p for p in sizes if max(p.width, p.height) <= PHOTO_MAX_SIDE] or sizes[:1])[-1]
    if photo.file_unique_id in PHOTO_CACHE:
        return PHOTO_CACHE[photo.file_unique_id]
    if not goydik.enabled():
        return None
    try:
        tg_file = await bot.get_file(photo.file_id, read_timeout=FILE_TIMEOUT)
        data = await tg_file.download_as_bytearray(read_timeout=FILE_TIMEOUT)
        about = await goydik.describe_photo(bytes(data), "image/jpeg", caption or "")
    except Exception:
        log.warning("couldn't describe a picture", exc_info=True)
        return None
    PHOTO_CACHE[photo.file_unique_id] = about
    while len(PHOTO_CACHE) > PHOTO_CACHE_SIZE:
        del PHOTO_CACHE[next(iter(PHOTO_CACHE))]  # the oldest one
    return about


async def media_mark(bot, chat_data, msg):
    """«[гифка: ...]» or «[фото: ...]» for the GIF or picture in `msg`, saying what's on it;
    the bare mark if it couldn't be described, None if there's neither. The description also
    goes into the group log, so Гойдик still knows what was there a few messages later."""
    if msg.animation:
        kind, about = "гифка", await gif_about(bot, msg.chat_id, msg.animation, msg.caption)
    elif msg.photo:
        kind, about = "фото", await photo_about(bot, msg.photo, msg.caption)
    else:
        return None
    if not about:
        return f"[{kind}]"
    for entry in chat_data.get("recent", ()):
        if entry["id"] == msg.message_id:
            entry["text"] = entry["text"].replace(f"[{kind}]", f"[{kind}: {about}]", 1)
    return f"[{kind}: {about}]"


def recent_lines(chat_data, exclude_id):
    return [f"{m['who']}: {m['text']}" for m in chat_data.get("recent", ()) if m["id"] != exclude_id]


async def keep_typing(bot, chat_id, message_thread_id=None):
    """Telegram shows "typing..." for 5 seconds, and Gemini often thinks longer."""
    while True:
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING, message_thread_id=message_thread_id)
        except Exception:
            log.warning("couldn't send typing action", exc_info=True)
        await asyncio.sleep(4)


async def talk(msg, text, context, author=None, note=None):
    """Answer `msg` with Гойдик. `author` and `text`: the message he answers, by default the
    sender's; `note`: why he's answering it, see called_on()."""
    if not goydik.enabled():
        await msg.reply_text(GOYDIK_ASLEEP)
        return
    author = author or display_name(msg.from_user)
    in_group = msg.chat.type != Chat.PRIVATE
    if in_group:
        # The group log already has earlier questions and Гойдик's answers
        history, recent = [], recent_lines(context.chat_data, exclude_id=msg.message_id)
    else:
        history, recent = context.chat_data.setdefault("goydik_history", []), None

    typing = asyncio.create_task(keep_typing(context.bot, msg.chat_id))
    ok = False
    try:
        gifs = fresh_gifs(msg.chat_id, text, recent) if in_group else None
        # "кинь гифку": the caller's own words, not the «[гифка: ...]» marks in `text`
        want_gif = bool(GIF_REQUEST.search(msg.text or msg.caption or ""))
        joke_context = await load_joke_context(msg, context)
        reply = await goydik.ask(history, author, text, recent=recent, gifs=gifs, note=note,
                                 want_gif=want_gif, joke_context=joke_context.text)
        log.info("Gemini joke context: person=%r personal=%d common=%d message_id=%s",
                 joke_context.person, joke_context.personal_count, joke_context.common_count, msg.message_id)
        ok = True
    except goydik.GoydikError as e:
        reply = goydik.Reply(str(e))
    except Exception:
        log.exception("goydik failed")
        reply = goydik.Reply(goydik.BROKEN)
    finally:
        typing.cancel()
    if reply is None:
        # A "reply and you're a loser" trap: Гойдик doesn't take the bait. Drop it from the
        # group log too, or Gemini keeps seeing it and stays silent on every next message
        forget(context.chat_data, msg.message_id)
        return
    sent = await send_gif(msg, reply) if reply.gif else None
    if sent:
        said = f"[гифка: {reply.gif['about']}] {reply.text}".strip()
    else:
        said = reply.text or "🗿"  # a GIF without a caption that couldn't be sent
        sent = await msg.reply_text(said)
    if ok and in_group and sent:
        # The bot doesn't receive its own messages, so add the answer to the log by hand
        remember(context.chat_data, sent.message_id, "Гойдик", said)


GIF_REQUEST = re.compile(r"гиф|gif", re.I)
FRESH_LINES = 5  # GIFs posted in the last few messages aren't sent back


def fresh_gifs(chat_id, text, recent):
    """The group's GIFs Гойдик may answer with (they're collected in groups only), minus the
    ones just posted: a GIF sent to him would fit his answer best, and he'd send it right
    back. Only the last few messages and his own answers count: the whole log is 30 messages,
    and while the collection is young that's every GIF it has."""
    seen = "\n".join([text] + recent[-FRESH_LINES:] + [line for line in recent if line.startswith("Гойдик:")])
    return [g for g in GIFS.choices(chat_id) if f"[гифка: {g['about']}]" not in seen]


async def send_gif(msg, reply):
    """Send the GIF Гойдик picked; None if Telegram no longer has it (then he answers with text)."""
    try:
        return await msg.reply_animation(reply.gif["id"], caption=reply.text or None)
    except Exception:
        log.warning("couldn't send a GIF from the collection", exc_info=True)
        return None


CALLED_EMPTY = "(тебя просто позвали, ничего не написав)"


def called_on(msg, text, username, mark=None):
    """(author, text, note) for Гойдик. Tagged in a reply to someone else's message, he's
    asked about that message, so it becomes the message to him and whoever called him goes
    into the note. Given as the caller's words with a quote, it lost to the caller's dossier,
    and he roasted the caller. `mark`: media_mark() of the replied message."""
    caller = display_name(msg.from_user)
    replied = msg.reply_to_message
    if not replied or not replied.from_user or replied.from_user.username == username:
        return caller, text, None  # reply to Гойдик himself: it's already in the history
    # Text with marks like «[видео]», «[стикер 😂]»; a described GIF or picture replaces its bare mark
    quoted = describe_message(replied, username)
    if mark:
        quoted = re.sub(r"\[(?:фото|гифка)\]", lambda _: mark, quoted, count=1)
    if not quoted:
        return caller, text, None
    added = f" со словами «{text}»" if text else ""
    # Naming whom to answer matters: "answer this message" alone, he still went for the caller
    target = replied.from_user.first_name or replied.from_user.full_name
    note = f"тебя позвал {caller}{added}; прокомментируй сообщение от {target}"
    return display_name(replied.from_user), quoted, note


def mentions_bot(msg, username):
    me = f"@{username}".lower()
    for ent, text in list(msg.parse_entities().items()) + list(msg.parse_caption_entities().items()):
        if ent.type == MessageEntity.MENTION and text.lower() == me:
            return True
    return False


def strip_mention(text, username):
    """'слышь @goydik_bot пиво будешь' -> 'слышь пиво будешь'."""
    text = re.sub(rf"@{re.escape(username)}\b", "", text or "", flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


async def load_joke_context(msg, context):
    bot_username = username_key(context.bot.username)
    mentions = []
    entities = list(msg.parse_entities().items()) + list(msg.parse_caption_entities().items())
    for entity, value in sorted(entities, key=lambda item: item[0].offset):
        if entity.type == MessageEntity.TEXT_MENTION and entity.user and not entity.user.is_bot:
            mentions.append(joke_admin.user_identity(entity.user))
        elif entity.type == MessageEntity.MENTION and username_key(value) != bot_username:
            mentions.append(Identity(value, username_key(value)))
    replied = msg.reply_to_message
    reply_user = replied.from_user if replied else None
    reply = joke_admin.user_identity(reply_user) if reply_user and not reply_user.is_bot else None
    sender = joke_admin.user_identity(msg.from_user)
    text = strip_mention(msg.text or msg.caption, context.bot.username)
    return await asyncio.to_thread(context.bot_data["jokes"].context_details, text, mentions, reply, sender)


async def goydik_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    replied = msg.reply_to_message
    mark = await media_mark(context.bot, context.chat_data, replied) if replied else None
    author, text, note = called_on(msg, command_text(msg), context.bot.username, mark)
    if not text:
        await msg.reply_text(GOYDIK_USAGE)
        return
    await talk(msg, text, context, author, note)


def replies_to_goydik(msg, username):
    """A reply to one of Гойдик's text answers (replies to the bot's GIFs don't count)."""
    replied = msg.reply_to_message
    return bool(
        replied and replied.from_user and replied.from_user.username == username
        and replied.text and not replied.animation
    )


async def group_goydik(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """In groups Гойдик answers when the bot is tagged ('@goydik_bot как дела')
    or when someone replies to his message."""
    msg = update.message
    username = context.bot.username
    if not (mentions_bot(msg, username) or replies_to_goydik(msg, username)):
        return  # someone else was tagged or answered
    text = strip_mention(msg.text or msg.caption, username)
    mark = await media_mark(context.bot, context.chat_data, msg)
    if mark:
        # A GIF or picture sent to Гойдик: tell him what's on it, or he says he can't see it
        text = f"{mark} {text}".strip()
    replied = msg.reply_to_message
    replied_mark = await media_mark(context.bot, context.chat_data, replied) if replied else None
    author, text, note = called_on(msg, text, username, replied_mark)
    # A reply with just a sticker or photo: tell Гойдик what it was
    text = text or describe_message(msg, username)
    # Just "@bot" with nothing else: Гойдик reacts to being called
    await talk(msg, text or CALLED_EMPTY, context, author, note)


async def private_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not goydik.enabled():
        await start(update, context)
        return
    await talk(msg, strip_mention(msg.text, context.bot.username) or CALLED_EMPTY, context)


# --- Incidents ------------------------------------------------------------------------


def describe_user(user):
    if user is None:
        return "неизвестно"
    parts = [user.full_name]
    if user.username:
        parts.append(f"@{user.username}")
    parts.append(f"id {user.id}")
    return ", ".join(parts)


async def report_incident(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    text = " ".join(context.args).strip()
    replied = msg.reply_to_message
    if not text and not replied:
        await msg.reply_text(INC_USAGE)
        return

    admin_chat = os.environ.get("ADMIN_CHAT_ID")
    if not admin_chat:
        log.warning("/inc used but ADMIN_CHAT_ID is not set")
        await msg.reply_text("Сейчас сообщить о проблеме нельзя: бот ещё не настроен 😿")
        return

    user = msg.from_user
    last = context.bot_data.setdefault("inc_last", {})
    now = time.monotonic()
    if user and now - last.get(user.id, -INC_COOLDOWN) < INC_COOLDOWN:
        await msg.reply_text("Ты только что отправил инцидент, подожди минуту.")
        return

    inc_id = secrets.token_hex(3)
    report = (
        f"🚨 Инцидент #{inc_id}\n"
        f"От: {describe_user(user)}\n"
        f"Чат: {msg.chat_id}\n"
        f"Время: {msg.date:%Y-%m-%d %H:%M} UTC\n\n"
        f"{text or '(без описания, см. пересланное сообщение)'}"
    )
    try:
        # Plain text, no parse_mode: user text can't break formatting
        await context.bot.send_message(admin_chat, report)
        if replied:
            await context.bot.forward_message(admin_chat, msg.chat_id, replied.message_id)
    except Exception:
        log.exception("failed to deliver incident %s", inc_id)
        await msg.reply_text("Не получилось отправить инцидент, попробуй позже 😿")
        return

    if user:
        last[user.id] = now
    log.info("incident #%s from %s", inc_id, describe_user(user))
    await msg.reply_text(f"Спасибо! Инцидент #{inc_id} отправлен, разберусь.")


# --- Setup ----------------------------------------------------------------------------


async def startup(app):
    await asyncio.to_thread(app.bot_data["jokes"].initialize)
    # The menu next to the input field in Telegram
    await app.bot.set_my_commands([
        BotCommand("gif", "Сделать гифку из картинки, видео или ссылки"),
        BotCommand("video", "Прислать видео по ссылке"),
        BotCommand("goydik", "Спросить Гойдика"),
        BotCommand("briefly", "Кратко пересказать переписку в группе"),
        BotCommand("inc", "Сообщить о проблеме"),
        BotCommand("help", "Что умеет бот"),
    ])


async def shutdown(app):
    live_roster = app.bot_data["live_group_roster"]
    if live_roster is not None:
        await live_roster.close()


def build_app(token):
    # A few updates at once, so one long video doesn't block everyone else.
    # Not more: parallel ffmpeg runs would eat the free instance's memory
    app = (
        Application.builder().token(token).post_init(startup).post_shutdown(shutdown)
        .concurrent_updates(4).build()
    )
    app.bot_data["jokes"] = store_from_env()
    app.bot_data["live_group_roster"] = TelegramGroupRoster.from_env(token)
    # Only new messages. Without this the bot would also answer posts in the incidents
    # channel and crash on edited messages (update.message is None there)
    new_msg = filters.UpdateType.MESSAGE
    private = new_msg & filters.ChatType.PRIVATE
    groups = new_msg & filters.ChatType.GROUPS
    mention = filters.Entity("mention") | filters.CaptionEntity("mention")
    tag_all_filter = filters.Regex(TAG_ALL) | filters.CaptionRegex(TAG_ALL)

    # Group -1 runs before the handlers below and doesn't stop them
    edits = filters.UpdateType.EDITED_MESSAGE & filters.ChatType.GROUPS
    app.add_handler(MessageHandler(groups | edits, record_group_message), group=-1)

    app.add_handler(MessageHandler((private | groups) & filters.TEXT, joke_menu.handle_text), group=-2)
    app.add_handler(CallbackQueryHandler(joke_menu.handle_callback, pattern=joke_menu.CALLBACK))
    app.add_handler(CommandHandler(["start", "help"], start, filters=new_msg))
    app.add_handler(CommandHandler("all", tag_all, filters=groups))
    app.add_handler(CommandHandler("briefly", briefly_command, filters=private | groups))
    app.add_handler(CommandHandler("gif", gif_command, filters=new_msg))
    app.add_handler(CommandHandler("video", video_command, filters=new_msg))
    app.add_handler(CommandHandler(["goydik", "g"], goydik_command, filters=new_msg))
    app.add_handler(CommandHandler("inc", report_incident, filters=new_msg))
    app.add_handler(CommandHandler("jokes", joke_menu.open_menu, filters=private | groups))
    app.add_handler(CommandHandler(joke_admin.COMMANDS, joke_admin.handle, filters=new_msg))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(joke_admin.COMMAND),
                                   joke_admin.handle))
    app.add_handler(CommandHandler("id", show_id, filters=new_msg | filters.UpdateType.CHANNEL_POST))
    media = (
        filters.PHOTO | filters.ANIMATION | filters.VIDEO | filters.VIDEO_NOTE
        | filters.Sticker.ALL | filters.Document.ALL
    )
    link = filters.Entity("url") | filters.Entity("text_link")
    standalone_url = filters.Entity("url") & filters.Regex(r"^\s*\S+\s*$")
    app.add_handler(MessageHandler(groups & tag_all_filter & ~filters.COMMAND, tag_all))
    app.add_handler(MessageHandler(groups & standalone_url, handle_link))
    # One handler for tags and replies: both may come in one message, and only the first
    # matching handler of a group runs
    app.add_handler(MessageHandler(groups & (mention | filters.REPLY) & ~filters.COMMAND, group_goydik))
    app.add_handler(MessageHandler(private & media, handle_media))
    app.add_handler(MessageHandler(private & link & ~filters.COMMAND, handle_link))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, private_text))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, start))
    return app


def main():
    token = os.environ["BOT_TOKEN"]
    # Python 3.14 no longer creates a loop implicitly, PTB expects one
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = build_app(token)
    allowed_updates = [kind for kind in Update.ALL_TYPES if kind != Update.CHAT_MEMBER]

    webhook_url = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if webhook_url:
        # The secret path keeps strangers from posting fake updates
        path = hashlib.sha256(token.encode()).hexdigest()[:32]
        port = int(os.environ.get("PORT", 8080))
        log.info("webhook mode on port %s", port)
        app.run_webhook(
            listen="0.0.0.0", port=port, url_path=path,
            webhook_url=f"{webhook_url.rstrip('/')}/{path}",
            allowed_updates=allowed_updates,
        )
    else:
        log.info("polling mode")
        app.run_polling(allowed_updates=allowed_updates)


if __name__ == "__main__":
    main()
