"""Translate Telegram messages into conversation data."""
import re

from telegram import MessageEntity

from goydik.application.chat import Question
from goydik.domain.jokes import Identity, username_key

MEDIA_MARKS = [
    ("photo", "[фото]"), ("video", "[видео]"), ("animation", "[гифка]"), ("video_note", "[кружок]"),
    ("voice", "[голосовое]"), ("audio", "[музыка]"), ("document", "[файл]"), ("poll", "[опрос]"),
]


def user_identity(user):
    return Identity(user.full_name, user.username, user.id) if user else None


def command_text(msg):
    """Text after the command: '/goydik@bot как дела' -> 'как дела' (keeps line breaks)."""
    parts = (msg.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def display_name(user):
    """'Артём Стажер (@Blaugranass)': people.txt finds people in its dossier by name or username."""
    if user is None:
        return "кто-то"
    return f"{user.full_name} (@{user.username})" if user.username else user.full_name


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


def topic_id(msg):
    return msg.message_thread_id if msg.is_topic_message and msg.message_thread_id != 1 else None


def called_on(msg, text, username, mark=None):
    """(author, text, note) for Гойдик. Tagged in a reply to someone else's message, he's
    asked about that message, so it becomes the message to him and whoever called him goes
    into the note. Given as the caller's words with a quote, it lost to the caller's dossier,
    and he roasted the caller. `mark`: media_mark() of the replied message."""
    caller = display_name(msg.from_user)
    replied = msg.reply_to_message
    if not replied or not replied.from_user:
        return caller, text, None
    if replied.from_user.username == username:
        previous = mark or describe_message(replied, username)
        return caller, text, f"ответ на твою реплику «{previous[:500]}»" if previous else None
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


def replies_to_goydik(msg, username):
    """Continue a conversation after text, GIF or sticker replies."""
    replied = msg.reply_to_message
    return bool(
        replied and replied.from_user and replied.from_user.username == username
        and (replied.text or replied.animation or replied.sticker)
    )


def question_from(msg, username, in_group, author, text, note):
    bot_username = username_key(username)
    mentions = []
    entities = list(msg.parse_entities().items()) + list(msg.parse_caption_entities().items())
    for entity, value in sorted(entities, key=lambda item: item[0].offset):
        if entity.type == MessageEntity.TEXT_MENTION and entity.user and not entity.user.is_bot:
            mentions.append(user_identity(entity.user))
        elif entity.type == MessageEntity.MENTION and username_key(value) != bot_username:
            mentions.append(Identity(value, username_key(value)))
    replied = msg.reply_to_message
    reply_user = replied.from_user if replied else None
    reply = user_identity(reply_user) if reply_user and not reply_user.is_bot else None
    sender = user_identity(msg.from_user)
    return Question(
        chat_id=msg.chat_id, message_id=msg.message_id, in_group=in_group,
        author=author or display_name(msg.from_user), text=text, note=note,
        caller_text=strip_mention(msg.text or msg.caption, username),
        mentions=mentions, replied=reply, sender=sender, topic=topic_id(msg),
        parent=replied.message_id if replied else None,
    )
