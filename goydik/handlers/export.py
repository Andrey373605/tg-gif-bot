"""Private exports for the configured Telegram account."""
import asyncio
import re
from dataclasses import dataclass, field

from telegram import InputFile, Message
from telegram.error import TelegramError

from goydik.application.export import export_parts
from goydik.application.ports import StorageError, TrainingRepository
from goydik.handlers.joke_admin import JokeAdmin

CALLBACK = re.compile(r"^export:(csv|jsonl):(1|7|30|all)$")
USAGE = (
    "/export_learning csv all — все примеры\n"
    "/export_learning jsonl 30 rated — за 30 дней с реакциями\n"
    "Доступно от 1 до 3650 дней. /scope ограничивает выгрузку выбранной группой."
)


@dataclass
class ExportHandlers:
    admin: JokeAdmin
    store: TrainingRepository
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, update, context):
        query = update.callback_query
        if not await self.admin.can_manage(update, context) or (query and not isinstance(query.message, Message)):
            if query:
                await query.answer()
            return
        msg = update.effective_message
        if query:
            await query.answer()
            args = query.data.split(":")[1:]
        else:
            args = list(context.args)
        rated = bool(args and args[-1] == "rated")
        if rated:
            args.pop()
        fmt = args.pop(0) if args and args[0] in ("csv", "jsonl") else "csv"
        period = args.pop(0) if args else "all"
        if args or (period != "all" and not (re.fullmatch(r"[1-9]\d{0,3}", period) and int(period) <= 3650)):
            await msg.reply_text(USAGE)
            return
        days = 0 if period == "all" else int(period)
        chat = context.user_data.get("target_chat")
        if self.lock.locked():
            await msg.reply_text("Выгрузка уже идёт.")
            return
        async with self.lock:
            parts = export_parts(self.store, fmt, days, rated, chat)
            number = 0
            try:
                while (part := await asyncio.to_thread(next, parts, None)) is not None:
                    data, count = part
                    number += 1
                    file = InputFile(data, filename=f"goydik_learning_{period}_{number:03}.{fmt}")
                    scope = f"группа {chat}" if chat else "все группы"
                    await msg.reply_document(file, caption=f"Обучение · {scope} · часть {number} · строк {count}",
                                             write_timeout=90)
            except (StorageError, TelegramError):
                await msg.reply_text("Выгрузка прервалась. Попробуй ещё раз или выбери меньший период.")
                return
            if not number:
                await msg.reply_text("Нет примеров по этому фильтру.\n" + USAGE)
