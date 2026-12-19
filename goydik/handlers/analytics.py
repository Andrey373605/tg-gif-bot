"""Read-only Telegram reports. Authorize every command and every callback."""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError

from goydik.application.consolidation import BATCH_SIZE, MAX_BATCH_SIZE, MIN_AGE_SECONDS
from goydik.application.metrics import ModelMetrics
from goydik.application.ports import ModelInfo, Reports, StorageError
from goydik.domain.routing import TASKS
from goydik.domain.memory import LOCAL
from goydik.handlers.joke_admin import JokeAdmin
from goydik.handlers.joke_menu import render

log = logging.getLogger(__name__)

COMMANDS = {"stats": "overview", "models": "models", "model_stats": "models",
            "top_jokes": "jokes", "gif_stats": "gifs", "learning": "learning"}
PAGES = {"overview": "Обзор", "models": "Модели", "learning": "Обучение", "jokes": "Приколы", "gifs": "Гифки"}
TASK_NAMES = {"all": "Все", "reply": "Диалоги", "summary": "Сводки", "gif": "GIF", "photo": "Фото", "learning": "Обучение"}
CALLBACK = re.compile(r"^stats:(overview|models|learning|jokes|gifs):(1|7|30):(all|reply|summary|gif|photo|learning)$")
ACTIONS = {"reply": "Текст", "gif": "Гифки", "sticker": "Стикеры", "reaction": "Гойдик ответил реакцией",
           "silence": "Промолчал", "error": "Ошибки"}
INTENTS = {"banter": "болтовня", "technical": "технические вопросы", "question": "вопросы",
           "serious": "серьёзные темы", "support": "поддержка", "celebrate": "поздравления",
           "clarify": "уточнения", "laugh": "смех", "tease": "подколы", "story": "байки",
           "gif": "просьбы о гифке", "sticker": "просьбы о стикере", "bait": "ловушки"}
USAGE = ("Период в днях — 1, 7 или 30. Например /stats 7, /top_jokes 30, /gif_stats 7, /learning 30.\n"
         "Для моделей — /models 7 reply. Задачи — all, reply, summary, gif, photo, learning.")


def keyboard(page, days, task):
    def button(label, dest, period, kind, current):
        return InlineKeyboardButton(("• " if current else "") + label, callback_data=f"stats:{dest}:{period}:{kind}")

    pages = [button(label, key, days, "all", key == page) for key, label in PAGES.items()]
    rows = [pages[:3], pages[3:]]
    if page == "learning":
        rows.append([InlineKeyboardButton(f"Скачать {fmt.upper()}", callback_data=f"export:{fmt}:{days}")
                     for fmt in ("csv", "jsonl")])
    if page == "models":
        rows.append([button(label, page, days, key, key == task) for key, label in TASK_NAMES.items()])
    rows.append([button(label, page, length, task, days == length)
                 for label, length in (("24 часа", 1), ("7 дней", 7), ("30 дней", 30))])
    rows.append([button("Обновить", page, days, task, False),
                 InlineKeyboardButton("В меню", callback_data="jokes:home")])
    return InlineKeyboardMarkup(rows)


def seconds(value):
    return "—" if value is None else f"{value / 1000:.2f} с"


def overview(report):
    count = sum(report.actions.get(k, 0) for k in ("reply", "gif", "sticker", "reaction"))
    lines = [f"Чатов с обращениями — {report.chats} · ответов — {count}"]
    for key, label in ACTIONS.items():
        lines.append(f"{label} — {report.actions.get(key, 0)}")
    lines += [f"\nОценено сообщений — {report.rated} · 👍 {report.positive} · 👎 {report.negative}",
              f"Повторных генераций из-за похожей шутки — {report.retries}",
              f"В среднем от вопроса до отправки — {seconds(report.elapsed_ms)}"]
    if report.intents:
        top = sorted(report.intents.items(), key=lambda pair: pair[1], reverse=True)[:5]
        lines.append("\nЧаще всего — " + ", ".join(f"{INTENTS.get(k, k)} ({n})" for k, n in top))
    return lines


def models(rows, order, task):
    lines = [f"Задачи — {TASK_NAMES[task].lower()}",
             "p50 и p95 по успешным запросам. Отмены и блокировки исключены из ошибок."]
    for row in rows:
        lines += [f"\n{row.model[:64]} · успешно {row.ok}/{row.attempts}",
                  f"p50 {seconds(row.median)} · p95 {seconds(row.p95)}",
                  f"Ошибок {row.errors}, из них таймаутов {row.timeouts}, HTTP 429 — {row.throttled}",
                  f"В резерве {row.fallback} · параллельно {row.parallel} · отмен {row.cancelled} · блокировок {row.blocked}"]
    if not rows:
        lines.append("За этот период замеров нет.")
    if order:
        lines.append("\nПорядок вызова сейчас")
        for key, names in order.items():
            queue = " → ".join(name[:48] for name in names[:6]) or "все модели на паузе"
            lines.append(TASK_NAMES[key] + " — " + queue)
    return lines


def ranked(rows, prefix=""):
    def line(row):
        label = ACTIONS.get(row.label, row.label)
        return f"{prefix}{label} · {row.uses} раз · 👍 {row.positive} · 👎 {row.negative}"
    if not rows:
        return ["Пока нет данных."]
    positive = [line(row) for row in rows if row.positive > row.negative]
    negative = [line(row) for row in reversed(rows) if row.negative > row.positive]
    neutral = [line(row) for row in rows if row.positive == row.negative]
    lines = []
    for label, group in (("Чаще одобряют", positive), ("Чаще не одобряют", negative), ("Без перевеса", neutral)):
        if group:
            lines += ["\n" + label, *group[:5]]
    return lines


@dataclass
class AnalyticsHandlers:
    admin: JokeAdmin
    reports: Reports
    metrics: ModelMetrics
    model: ModelInfo | None

    async def screen(self, page, days, task):
        period = "24 часа" if days == 1 else f"{days} дней"
        lines = [f"{PAGES[page]} · {period} · все чаты\n"]
        if page == "overview":
            lines += overview(await asyncio.to_thread(self.reports.overview, days))
        elif page == "models":
            await self.metrics.flush()
            tasks = TASKS if task == "all" else (task,)
            order = {k: self.model.model_order(k) for k in tasks} if self.model else {}
            rows = await asyncio.to_thread(self.reports.model_stats, days, task)
            lines += models(rows, order, task)
        elif page == "learning":
            humor, notes, _ = await asyncio.to_thread(self.reports.learning_counts)
            queue = await asyncio.to_thread(self.reports.queue_stats, BATCH_SIZE, MIN_AGE_SECONDS)
            lines += [f"Сейчас в памяти групп — {humor} местных шуток из разговоров участников",
                      f"Автоматически найдено — стилей групп {queue.group_styles}, "
                      f"общих наблюдений {queue.group_facts}, мемов {queue.auto_lore}",
                      f"Заметок из диалогов с ботом — {notes} · в очереди диалогов — {queue.total}",
                      f"С откликами в очереди — {queue.rated} · обработано и сохранено — {queue.archived}",
                      f"Максимум в одной группе — {queue.max_mature} · партия от {BATCH_SIZE} до {MAX_BATCH_SIZE}",
                      f"Групп с готовой партией — {queue.ready_groups}",
                      f"Партий в базе — {queue.batches}, из них без заметок — {queue.empty}"]
            if queue.last_batch is not None:
                date = datetime.fromtimestamp(queue.last_batch, LOCAL)
                lines.append(f"Последняя партия — {date:%d.%m %H:%M} по Минску, заметок — {queue.last_notes}")
            if self.model is None:
                lines.append("Разбор остановлен, Gemini не настроен.")
            elif queue.ready_groups and not self.model.model_order("learning"):
                lines.append("Разбор отложен, все модели обучения на паузе.")
            lines.append("\nФорматы ответов")
            for row in await asyncio.to_thread(self.reports.rankings, days, "formats"):
                lines.append(f"{ACTIONS[row.label]} · оценено {row.rated}/{row.uses} · 👍 {row.positive} · 👎 {row.negative}")
            lines += ["\nТон текстовых ответов"]
            lines += ranked(await asyncio.to_thread(self.reports.rankings, days, "tones"))
            learned = await asyncio.to_thread(self.reports.adaptations)
            lines += ["\nАдаптация по последним 500 оценённым ответам в каждой группе",
                      f"Тон чаще выбирается в {learned.tones_up} случаях, реже в {learned.tones_down}",
                      f"Гифки чаще — {learned.faster} · реже — {learned.slower}",
                      f"Гифок с низкой оценкой — {learned.suppressed}"]
            lines += ["\nОтчёт общий. В каждом чате Гойдик меняет предпочтения отдельно, "
                      "начиная с трёх оценённых ответов. /style важнее общей статистики.\n\nКнопки выгрузки учитывают текущий /scope. Вся история — /export_learning csv all."]
        else:
            if page == "gifs":
                counts = await asyncio.to_thread(self.reports.media_stats)
                lines += [f"В коллекциях сейчас — {counts.gifs}, с описанием — {counts.described}",
                          f"Кэш конвертаций — {counts.converted} · описаний фото — {counts.photos}",
                          "Коды гифок скрывают исходные идентификаторы Telegram."]
            else:
                lines += ["Текст прикола можно открыть через /joke_show номер."]
            lines += ranked(await asyncio.to_thread(self.reports.rankings, days, page), "#")
        return "\n".join(lines)[:3900], keyboard(page, days, task)

    async def reaction_status(self, update, context):
        if not await self.admin.can_manage(update, context):
            return
        msg = update.effective_message
        chat = context.user_data.get("target_chat")
        if not chat:
            await msg.reply_text("Сначала выбери группу через /scope.")
            return
        try:
            member = await context.bot.get_chat_member(chat, context.bot.id)
            webhook = await context.bot.get_webhook_info()
        except TelegramError as error:
            log.warning("Reaction diagnostics failed (%s)", type(error).__name__)
            await msg.reply_text("Telegram не дал проверить права бота или настройки webhook для этой группы.")
            return
        is_admin = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        enabled = {Update.MESSAGE_REACTION, Update.MESSAGE_REACTION_COUNT} <= set(webhook.allowed_updates or ())
        lines = [f"Группа {chat}", f"Бот — {'администратор' if is_admin else 'без прав администратора'}"]
        if webhook.url:
            lines.append("События реакций в webhook — " + ("включены" if enabled else "не подтверждены"))
        else:
            lines.append("Webhook отсутствует. При polling настройки подписки задаются при запуске.")
        if not is_admin:
            lines.append("Telegram не присылает реакции без статуса администратора. "
                         "Для эмодзи назначь бота администратором и поставь новую реакцию на его ответ. "
                         "Текстовые ответы оцениваются и без этих прав.")
        state = context.application.chat_data.get(chat)
        tracker = state.reactions if state else None
        lines += ["\nС момента запуска в этой группе",
                  f"Событий реакций на все сообщения — {tracker.received if tracker else 0}",
                  f"Совпало с ответами бота — {tracker.matched if tracker else 0}",
                  f"Ошибок записи — {tracker.errors if tracker else 0}"]
        try:
            stats = await asyncio.to_thread(self.reports.reaction_stats, chat)
        except StorageError:
            log.warning("Could not read reaction statistics", exc_info=True)
            lines.append("Статистика базы временно недоступна.")
        else:
            lines += ["\nВ базе по этой группе",
                      f"За 30 дней ответов — {stats.replies}, голосов за и против — {stats.votes}",
                      f"В очереди обучения с оценками или реакциями — {stats.rated_pending} из {stats.pending}"]
        await msg.reply_text("\n".join(lines))

    async def command(self, update, context):
        if not await self.admin.can_manage(update, context):
            return
        msg = update.effective_message
        page = COMMANDS[msg.text.split()[0].split("@")[0][1:].lower()]
        args = context.args
        if (len(args) > (2 if page == "models" else 1) or (args and args[0] not in {"1", "7", "30"})
                or (len(args) == 2 and args[1] not in TASK_NAMES)):
            await msg.reply_text(USAGE)
            return
        try:
            text, markup = await self.screen(page, int(args[0]) if args else 7, args[1] if len(args) > 1 else "all")
        except StorageError:
            await msg.reply_text("Аналитика временно недоступна.")
            return
        await msg.reply_text(text, reply_markup=markup)

    async def callback(self, update, context):
        query = update.callback_query
        if not isinstance(query.message, Message) or not await self.admin.can_manage(update, context):
            await query.answer("Только для администратора.", show_alert=True)
            return
        await query.answer()
        _, page, days, task = query.data.split(":")
        try:
            await render(query, await self.screen(page, int(days), task))
        except StorageError:
            await query.message.reply_text("Аналитика временно недоступна.")
