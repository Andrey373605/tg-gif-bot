"""Group message recording, /briefly and /all."""
import asyncio
import logging
import re
from dataclasses import dataclass
from html import escape

from telegram import Chat, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError

from goydik.application.ports import GroupPeerUnavailable, GroupSource, GroupUnavailable, IncompleteGroupRoster
from goydik.application.summaries import SummaryRequest, SummaryService
from goydik.domain import history as briefly
from goydik.handlers.common import GOYDIK_ASLEEP, Context, typing
from goydik.handlers.messages import describe_message, display_name, topic_id

log = logging.getLogger(__name__)
TAG_ALL = re.compile(r"(?<![\w@])@all(?![\w@])", re.IGNORECASE)
MENTIONS_PER_MESSAGE = 30


@dataclass
class GroupHandlers:
    groups: GroupSource | None
    summaries: SummaryService | None
    learn_humor: bool = False

    async def tag_all(self, update: Update, context: Context):
        msg = update.message
        live_roster = self.groups
        if live_roster is None:
            await msg.reply_text("Для /all администратору бота нужно настроить Telegram MTProto.")
            return
        try:
            member_count = await context.bot.get_chat_member_count(msg.chat_id)
            members = await live_roster.members(msg.chat_id, member_count)
        except IncompleteGroupRoster:
            await msg.reply_text("Telegram не дал полный список участников. Проверь мои права в группе и повтори /all.")
            return
        except GroupPeerUnavailable as error:
            log.warning("Could not access MTProto group %s (%s)", msg.chat_id, type(error).__name__)
            await msg.reply_text("Telegram не дал открыть эту группу через MTProto. Проверь, что я в группе, и повтори /all.")
            return
        except (GroupUnavailable, TelegramError) as error:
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

    async def record_group_message(self, update: Update, context: Context):
        """Keep group conversation context and the messages available to /briefly.
        Needs privacy mode off in @BotFather, otherwise Telegram sends only commands and tags."""
        msg = update.effective_message
        edited = update.edited_message is not None
        if self.learn_humor:
            sender, replied = msg.from_user, msg.reply_to_message
            eligible = (sender and not sender.is_bot and not msg.sender_chat and not msg.forward_origin
                        and not msg.has_protected_content and not (replied and replied.from_user
                                                                 and replied.from_user.is_bot))
            context.chat_data.humor.observe(
                msg.message_id, sender.id if eligible else None, msg.text or msg.caption or "",
                int(msg.date.timestamp()), topic_id(msg), replied.message_id if replied else None, edited=edited,
            )
        line = "" if (msg.text or "").startswith("/") else describe_message(msg, context.bot.username)
        session = context.chat_data.summaries
        if session is None and line and not edited and self.summaries is not None:
            session = context.chat_data.summary_session()
        if session is not None:
            sender = msg.from_user
            author_id = sender.id if sender and not msg.sender_chat else None
            author = sender.full_name if sender else "Участник"
            if msg.sender_chat:
                author = msg.sender_chat.title or "Участник"
            session.history.record(briefly.Entry(
                msg.message_id, topic_id(msg), author_id, author, msg.date, line[:briefly.MAX_TEXT],
            ), edited=edited)
        if not edited and not line:
            return
        who = display_name(msg.from_user)
        replied = msg.reply_to_message
        if replied and replied.from_user:
            # "Вася → Лена": names can't be declined automatically, an arrow reads fine
            target = "Гойдик" if replied.from_user.username == context.bot.username else replied.from_user.full_name
            who = f"{who} → {target}"
        sticker = None
        if msg.sticker and not msg.sticker.premium_animation and not msg.has_protected_content:
            sticker = {"id": msg.sticker.file_id, "emoji": msg.sticker.emoji or ""}
        context.chat_data.conversation.remember(
            msg.message_id, who, line, topic=topic_id(msg), parent=replied.message_id if replied else None,
            user_id=msg.from_user.id if msg.from_user else None, sticker=sticker, edited=edited,
        )

    async def briefly_command(self, update: Update, context: Context):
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
        if self.summaries is None:
            await msg.reply_text(GOYDIK_ASLEEP)
            return

        topic = topic_id(msg)
        author_id = msg.from_user.id if msg.from_user and not msg.sender_chat else None
        replied = msg.reply_to_message
        start_at = None
        if count is None and replied and replied.chat_id == msg.chat_id and topic_id(replied) == topic:
            start_at = replied.message_id

        request = SummaryRequest(
            chat_id=msg.chat_id, supergroup=msg.chat.type == Chat.SUPERGROUP,
            topic=topic, author_id=author_id, before=msg.message_id,
            now=msg.date, count=count, start_at=start_at,
        )
        async with typing(context.bot, msg.chat_id, topic):
            async with self.summaries.prepare(context.chat_data.summary_session(), request) as text:
                await msg.reply_text(text)
