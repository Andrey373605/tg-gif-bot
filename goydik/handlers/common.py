"""Bot help, incident reports and shared Telegram actions."""
import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from telegram import Chat, Update
from telegram.constants import ChatAction
from telegram.ext import CallbackContext, ExtBot

from goydik.domain.conversation import Conversation
from goydik.domain.group_humor import HumorWindow
from goydik.application.summaries import SummarySession
from goydik.handlers.joke_admin import JokeAdmin
from goydik.handlers.joke_menu import entry_keyboard
from goydik.handlers.reactions import ReactionTracker

log = logging.getLogger(__name__)
INC_COOLDOWN = 60  # seconds between reports from one user, so nobody can flood the admin
HELP = (
    "📹 Кинь ссылку на видео отдельным сообщением, и я пришлю ролик в этот чат. "
    "Можно также написать /video ссылка или ответить /video на сообщение со ссылкой.\n\n"
    "🎞 Гифки. В личке кинь картинку, GIF, видео, стикер или ссылку на картинку, "
    "а я верну гифку, которую можно сохранить в «Мои GIF». Из видео беру первые 20 секунд.\n\n"
    "🍺 Гойдик. Просто напиши мне что-нибудь, и ответит Гойдик, свой в компании. Может помочь с кодом, пошутить или кинуть гифку.\n\n"
    # {username} is filled from Telegram, so the text follows the bot whatever it's called
    "В групповых чатах отметь меня (@{username} вопрос), и ответит Гойдик. "
    "Если отметить меня в ответ на чьё-то сообщение, Гойдик его прокомментирует. "
    "А чтобы продолжить разговор, просто ответь на сообщение Гойдика.\n"
    "В группах бот сохраняет обращения к нему, свои ответы и отклики в архиве без автоматического удаления после разбора. "
    "Он отправляет примеры группами в Gemini для улучшения диалогов. Короткие ответы вроде «ахах» или «не смешно» тоже учитываются как оценки.\n"
    "Для понимания местных шуток бот может передавать Gemini короткие фрагменты разговоров между участниками и сохранять смысл повторяющихся фраз для этой группы.\n"
    "Команды для групп\n"
    "/all или @all — отметить участников группы\n"
    "/briefly — догнать переписку. Можно ответить на первое пропущенное сообщение или написать /briefly 100\n"
    "/gif — ответь этой командой на картинку, видео или ссылку, или напиши /gif ссылка\n"
    "/goydik вопрос — тоже спросить Гойдика\n"
    "/inc описание — сообщить о проблеме с ботом"
)
ADMIN_HELP = (
    "\n\n🔐 Управление в личке\n"
    "/scope — выбор группы, /scope me — вернуться к личке\n"
    "/style — настройки ответов · /lore — мемы · /gif_save — гифка для выбранной группы\n"
    "/memory — мои записи · /remember — добавить · /forget — удалить · /done — закрыть обещание\n"
    "/forgetme — удалить мои записи и настройки\n"
    "/jokes — приколы · /stats — аналитика · /models — задержки · /learning — обучение\n"
    "/export_learning — выгрузка CSV или JSONL · /reaction_status — проверить получение реакций"
)
GOYDIK_ASLEEP = "Гойдик сейчас спит 😴 (не настроен ключ Gemini)"
INC_USAGE = (
    "Опиши проблему после команды, например:\n"
    "/inc кинул ссылку на пин, бот ответил ошибкой\n\n"
    "Можно ответить командой /inc на сообщение, с которым что-то не так: я перешлю и его."
)


@dataclass
class ChatState:
    conversation: Conversation = field(default_factory=Conversation)
    humor: HumorWindow = field(default_factory=HumorWindow)
    summaries: SummarySession | None = None
    reactions: ReactionTracker = field(default_factory=ReactionTracker)

    def summary_session(self) -> SummarySession:
        if self.summaries is None:
            self.summaries = SummarySession()
        return self.summaries


Context = CallbackContext[ExtBot, dict, ChatState, dict]


async def show_id(update: Update, context: Context):
    # effective_message: in a channel the command arrives as channel_post, not message
    await update.effective_message.reply_text(f"chat id этого чата: {update.effective_chat.id}")


async def keep_typing(bot, chat_id, message_thread_id=None):
    """Telegram shows "typing..." for 5 seconds, and Gemini often thinks longer."""
    while True:
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING, message_thread_id=message_thread_id)
        except Exception:
            log.warning("couldn't send typing action", exc_info=True)
        await asyncio.sleep(4)


@asynccontextmanager
async def typing(bot, chat_id, topic=None):
    task = asyncio.create_task(keep_typing(bot, chat_id, topic))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def describe_user(user):
    if user is None:
        return "неизвестно"
    parts = [user.full_name]
    if user.username:
        parts.append(f"@{user.username}")
    parts.append(f"id {user.id}")
    return ", ".join(parts)


@dataclass
class BasicHandlers:
    admin: JokeAdmin
    admin_chat: str | None
    incidents: dict[int, float] = field(default_factory=dict)

    async def start(self, update: Update, context: Context):
        keyboard = None
        text = HELP.format(username=context.bot.username)
        if await self.admin.can_manage(update, context):
            text += ADMIN_HELP
            keyboard = entry_keyboard()
        await update.message.reply_text(text, reply_markup=keyboard)

    async def report_incident(self, update: Update, context: Context):
        msg = update.message
        text = " ".join(context.args).strip()
        replied = msg.reply_to_message
        if not text and not replied:
            await msg.reply_text(INC_USAGE)
            return

        admin_chat = self.admin_chat
        if not admin_chat:
            log.warning("/inc used but ADMIN_CHAT_ID is not set")
            await msg.reply_text("Сейчас сообщить о проблеме нельзя: бот ещё не настроен 😿")
            return

        user = msg.from_user
        last = self.incidents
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
