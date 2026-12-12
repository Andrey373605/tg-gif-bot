"""Telegram commands for administering the joke database."""
import asyncio
import logging
from dataclasses import dataclass
import re

from telegram.constants import ChatType

from goydik.application.ports import JokeAdminStore, StorageError
from goydik.domain.jokes import DEFAULT_PRIORITY
from goydik.handlers.messages import user_identity

log = logging.getLogger(__name__)
COMMANDS = ("jokes", "joke_add", "joke_list", "joke_show", "joke_edit", "joke_del", "joke_priority", "joke_alias")
COMMAND = re.compile(rf"^/({'|'.join(COMMANDS)})(?:@([A-Za-z0-9_]+))?(?:\s+([\s\S]*))?$", re.I)
COMMON = {"общий", "общие", "common"}
HELP = (
    "Управление приколами\n\n"
    "/stats — аналитика, /models — задержки, /learning — реакции на стиль.\n"
    "/joke_list — список с ID. Укажи @ник или «общий», чтобы отфильтровать.\n"
    "/joke_add общий | текст — добавить общий прикол.\n"
    "/joke_add @ник | текст — добавить прикол про человека. Можно ответить ему командой /joke_add текст.\n"
    "/joke_show ID — показать полный текст.\n"
    "/joke_edit ID | новый текст — изменить.\n"
    "/joke_priority ID 5 — задать приоритет от 1 до 5.\n"
    "/joke_del ID — удалить.\n"
    "/joke_alias @ник | кличка — добавить имя для поиска по тексту."
)


def positive_int(value, label, maximum=2**63 - 1):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 1 <= int(value) <= maximum:
        raise ValueError(f"{label} должно быть целым положительным числом.")
    return int(value)


def describe(row, *, preview=False):
    who = f"@{row['username']}" if row["username"] else (row["name"] or "общий")
    body = row["body"]
    if preview:
        body = " ".join(body.split())
        if len(body) > 220:
            body = body[:219] + "…"
    return f"#{row['id']} · {row['priority']}/5 · {who[:80]}\n{body}"


def manage(store, command, args, replied):
    if command == "jokes":
        return HELP
    if command == "joke_add":
        scope, separator, body = args.partition("|")
        if separator:
            scope = scope.strip()
            if not scope:
                raise ValueError("Укажи @ник, имя из базы или «общий» перед |.")
            target = None if scope.casefold() in COMMON else scope
        elif replied:
            target, body = replied, args
        else:
            raise ValueError("Напиши /joke_add общий | текст, /joke_add @ник | текст или ответь командой на сообщение человека.")
        return f"Добавлен прикол #{store.add(target, body)}. Приоритет {DEFAULT_PRIORITY}/5."

    if command == "joke_alias":
        target, separator, alias = args.partition("|")
        if not separator or not target.strip():
            raise ValueError("Формат команды — /joke_alias @ник | имя или кличка.")
        store.add_alias(target.strip(), alias)
        return "Имя добавлено."

    if command == "joke_list":
        target, separator, page_text = args.partition("|")
        page = positive_int(page_text, "Номер страницы", 1_000_000) if separator else 1
        target = target.strip()
        common = target.casefold() in COMMON
        rows, has_more = store.list(None if common else target or None, common=common, page=page)
        if not rows:
            return "На этой странице приколов нет."
        lines = [f"Приколы · страница {page}", *(describe(row, preview=True) for row in rows)]
        if has_more:
            lines.append(f"Следующая страница — /joke_list {target} | {page + 1}")
        return "\n\n".join(lines)

    if command == "joke_show":
        joke_id = positive_int(args, "ID")
        row = store.get(joke_id)
        return describe(row) if row else f"Прикол #{joke_id} не найден."

    if command == "joke_edit":
        number, separator, body = args.partition("|")
        if not separator:
            raise ValueError("Формат команды — /joke_edit ID | новый текст.")
        joke_id = positive_int(number, "ID")
        changed = store.edit(joke_id, body)
        result = f"Прикол #{joke_id} обновлён."
    elif command == "joke_priority":
        parts = args.split()
        if len(parts) != 2:
            raise ValueError("Формат команды — /joke_priority ID 1–5.")
        joke_id = positive_int(parts[0], "ID")
        priority = positive_int(parts[1], "Значение приоритета")
        changed = store.set_priority(joke_id, priority)
        result = f"Приоритет прикола #{joke_id} теперь {priority}/5."
    else:
        joke_id = positive_int(args, "ID")
        changed = store.delete(joke_id)
        result = f"Прикол #{joke_id} удалён."
    return result if changed else f"Прикол #{joke_id} не найден."


@dataclass
class JokeAdmin:
    store: JokeAdminStore
    chat_id: str | None

    def private_admin(self, chat, user):
        return bool(self.chat_id and chat and chat.type == ChatType.PRIVATE and user and not user.is_bot
                    and user.id == chat.id and str(user.id) == self.chat_id.strip())

    async def can_manage(self, update, context):
        return self.private_admin(update.effective_chat, update.effective_user)

    def protect(self, handler):
        async def guarded(update, context):
            if await self.can_manage(update, context):
                await handler(update, context)
            elif update.callback_query:
                await update.callback_query.answer()
        return guarded

    async def handle(self, update, context):
        msg = update.effective_message
        match = COMMAND.fullmatch(msg.text or "")
        if not match:
            return
        command, bot_name, args = match.groups()
        if bot_name and bot_name.casefold() != context.bot.username.casefold():
            return
        if not await self.can_manage(update, context):
            return
        replied = msg.reply_to_message
        person = user_identity(replied.from_user) if replied and replied.from_user and not replied.from_user.is_bot else None
        try:
            response = await asyncio.to_thread(manage, self.store, command.lower(), (args or "").strip(), person)
        except ValueError as error:
            response = str(error)
        except StorageError:
            log.exception("Joke database command failed")
            response = "Не удалось выполнить команду. Попробуй чуть позже."
        await msg.reply_text(response)
