"""Button-based Telegram administration for the joke database."""

import asyncio
import re
import logging
from dataclasses import dataclass, field

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup
from telegram.constants import ChatType
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop

from goydik.application.ports import StorageError
from goydik.domain.jokes import USERNAME
from goydik.handlers.joke_admin import COMMON, JokeAdmin, describe

log = logging.getLogger(__name__)

LABEL = "Управление приколами"
CALLBACK = re.compile(r"^jokes:")
RETRY = "Не удалось выполнить действие. Попробуй чуть позже."


@dataclass
class MenuState:
    target: str | int = ""
    page: int = 1
    pending: tuple[int, str, int, str | int] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def state_for(update, context):
    states = context.user_data.setdefault("joke_menus", {})
    chat_id = update.effective_chat.id
    if chat_id not in states:
        states[chat_id] = MenuState()
    return states[chat_id]


def entry_keyboard():
    return ReplyKeyboardMarkup([[LABEL]], resize_keyboard=True, is_persistent=True)


def button(label, action):
    return InlineKeyboardButton(label, callback_data=f"jokes:{action}")


def home():
    return LABEL, InlineKeyboardMarkup([
        [button("Список", "all"), button("Добавить", "add")],
        [button("Добавить кличку", "alias")],
        [InlineKeyboardButton("📊 Аналитика", callback_data="stats:overview:7:all")],
    ])


def list_screen(store, target, page):
    common = isinstance(target, str) and target.casefold() in COMMON
    rows, has_more = store.list(None if common else target or None, common=common, page=page)
    label = person_label(store.get_person(target)) if isinstance(target, int) else target
    lines = [f"Приколы · {label or 'все'} · страница {page}"]
    lines.extend(describe(row, preview=True) for row in rows)
    if not rows:
        lines.append("Здесь пока нет приколов.")
    keyboard = []
    for row in rows:
        joke_id = row["id"]
        keyboard.append([
            button(f"#{joke_id}", f"show:{joke_id}"),
            button("Изменить", f"edit:{joke_id}"),
            button("Удалить", f"confirm:{joke_id}"),
        ])
    pages = []
    if page > 1:
        pages.append(button("‹ Назад", f"list:{page - 1}"))
    if has_more:
        pages.append(button("Дальше ›", f"list:{page + 1}"))
    if pages:
        keyboard.append(pages)
    keyboard.extend([[button("Все", "all"), button("Общие", "common"), button("По человеку", "filter")],
                     [button("В меню", "home")]])
    return "\n\n".join(lines), InlineKeyboardMarkup(keyboard)


def person_label(person):
    name = person["name"]
    username = person["username"]
    if username and name.casefold() != f"@{username}".casefold():
        return f"{name} (@{username})"
    return name


def people_screen(store, action, page):
    people, has_more = store.list_people(page=page)
    keyboard = [[button(person_label(person)[:64], f"person:{action}:{person['id']}")] for person in people]
    pages = []
    if page > 1:
        pages.append(button("‹ Назад", f"people:{action}:{page - 1}"))
    if has_more:
        pages.append(button("Дальше ›", f"people:{action}:{page + 1}"))
    if pages:
        keyboard.append(pages)
    if action != "filter":
        keyboard.append([button("Добавить человека по @нику", f"manual:{action}")])
    keyboard.append([button("Назад", {"target": "add", "filter": "back", "alias": "home"}[action])])
    title = "Выбери человека" if people else "Здесь пока нет людей."
    return title, InlineKeyboardMarkup(keyboard)


def joke_screen(store, joke_id):
    row = store.get(joke_id)
    if row is None:
        return f"Прикол #{joke_id} не найден.", InlineKeyboardMarkup([[button("К списку", "back")]])
    return describe(row), InlineKeyboardMarkup([
        [button("Изменить", f"edit:{joke_id}"), button("Удалить", f"confirm:{joke_id}")],
        [button(f"{value} ★" if value == row["priority"] else str(value),
                f"priority:{joke_id}:{value}") for value in range(1, 6)],
        [button("К списку", "back"), button("В меню", "home")],
    ])


PROMPTS = {
    "body": "Ответь на это сообщение текстом прикола.",
    "target": "Ответь на это сообщение @ником нового человека.",
    "edit": "Ответь на это сообщение новым текстом прикола.",
    "alias": "Ответь на это сообщение @ником нового человека.",
    "alias_text": "Ответь на это сообщение новой кличкой.",
}


async def prompt_for(message, state, action, joke_id=0, target="", *, target_label=""):
    text = PROMPTS[action]
    if action in ("body", "alias_text"):
        label = target_label or str(target) or "общий прикол"
        text = f"Для кого: {label[:80]}.\n{text}"
    elif action == "edit":
        text = f"Прикол #{joke_id}\n\n{text}"
    # Only the admin who opened this prompt can submit its reply.
    force_reply = ForceReply() if message.chat.type == ChatType.PRIVATE else None
    prompt = await message.reply_text(text, reply_markup=force_reply)
    state.pending = (prompt.message_id, action, joke_id, target)


async def render(query, screen):
    text, markup = screen
    if (text, markup) != (query.message.text, query.message.reply_markup):
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest as error:
            if not str(error).casefold().startswith("message is not modified"):
                raise


def action_result(joke_id=0):
    buttons = [button("В меню", "home")]
    if joke_id:
        buttons.insert(0, button(f"Открыть #{joke_id}", f"show:{joke_id}"))
    return InlineKeyboardMarkup([buttons])


@dataclass
class JokeMenu:
    admin: JokeAdmin

    async def open_menu(self, update, context):
        if update.effective_chat.type != ChatType.CHANNEL and await self.admin.can_manage(update, context):
            state = state_for(update, context)
            async with state.lock:
                state.pending = None
                text, markup = home()
                await update.effective_message.reply_text(text, reply_markup=markup)
            return True
        return False

    async def handle_callback(self, update, context):
        query = update.callback_query
        if not isinstance(query.message, Message) or not await self.admin.can_manage(update, context):
            await query.answer("Управление доступно только администратору.", show_alert=True)
            return
        await query.answer()
        action, _, args = query.data.removeprefix("jokes:").partition(":")
        state = state_for(update, context)
        store = self.admin.store
        async with state.lock:
            state.pending = None
            try:
                if action == "home":
                    await render(query, home())
                elif action in ("all", "common", "list", "back"):
                    if action in ("all", "common"):
                        state.target = "общий" if action == "common" else ""
                        state.page = 1
                    page = int(args) if action == "list" else state.page
                    screen = await asyncio.to_thread(list_screen, store, state.target, page)
                    state.page = page
                    await render(query, screen)
                elif action == "add":
                    await render(query, ("Для кого прикол?", InlineKeyboardMarkup([
                        [button("Общий", "body"), button("Про человека", "target")],
                        [button("В меню", "home")],
                    ])))
                elif action in ("target", "filter", "alias", "people"):
                    mode, _, number = args.partition(":") if action == "people" else (action, "", "1")
                    if mode in ("target", "filter", "alias"):
                        await render(query, await asyncio.to_thread(people_screen, store, mode, int(number)))
                elif action == "person":
                    mode, _, number = args.partition(":")
                    if mode in ("target", "filter", "alias"):
                        person_id = int(number)
                        if mode == "filter":
                            screen = await asyncio.to_thread(list_screen, store, person_id, 1)
                            state.target, state.page = person_id, 1
                            await render(query, screen)
                        else:
                            person = await asyncio.to_thread(store.get_person, person_id)
                            next_action = "body" if mode == "target" else "alias_text"
                            await prompt_for(query.message, state, next_action, target=person_id,
                                             target_label=person_label(person))
                elif action == "manual" and args in ("target", "alias"):
                    await prompt_for(query.message, state, args)
                elif action == "body":
                    await prompt_for(query.message, state, action)
                elif action in ("edit", "confirm"):
                    joke_id = int(args)
                    row = await asyncio.to_thread(store.get, joke_id)
                    if row is None:
                        await query.message.reply_text(f"Прикол #{joke_id} не найден.")
                    elif action == "edit":
                        await prompt_for(query.message, state, action, joke_id)
                    else:
                        await render(query, (f"Удалить этот прикол?\n\n{describe(row, preview=True)}", InlineKeyboardMarkup([
                            [button("Подтвердить удаление", f"delete:{joke_id}"), button("Отмена", "back")],
                        ])))
                elif action in ("show", "priority", "delete"):
                    number, _, value = args.partition(":")
                    joke_id = int(number)
                    if action == "priority":
                        await asyncio.to_thread(store.set_priority, joke_id, int(value))
                    if action == "delete":
                        deleted = await asyncio.to_thread(store.delete, joke_id)
                        result = "удалён" if deleted else "не найден"
                        await render(query, (f"Прикол #{joke_id} {result}.", InlineKeyboardMarkup([
                            [button("К списку", "back"), button("В меню", "home")],
                        ])))
                    else:
                        await render(query, await asyncio.to_thread(joke_screen, store, joke_id))
            except ValueError as error:
                await query.message.reply_text(str(error))
            except StorageError:
                log.exception("Joke menu action failed")
                await query.message.reply_text(RETRY)

    async def handle_text(self, update, context):
        message = update.effective_message
        if message.chat.type == ChatType.PRIVATE and message.text == LABEL:
            if await self.open_menu(update, context):
                raise ApplicationHandlerStop
            return
        reply = message.reply_to_message
        if not reply or not context.user_data:
            return
        state = context.user_data.get("joke_menus", {}).get(message.chat.id)
        if not state or not state.pending or state.pending[0] != reply.message_id:
            return
        async with state.lock:
            if not state.pending or state.pending[0] != reply.message_id:
                raise ApplicationHandlerStop
            if not await self.admin.can_manage(update, context):
                raise ApplicationHandlerStop
            _, action, joke_id, target = state.pending
            text = message.text.strip()
            store = self.admin.store
            try:
                if action in ("target", "alias"):
                    if not text.startswith("@") or not USERNAME.fullmatch(text[1:]):
                        raise ValueError("Укажи @ник нового человека.")
                    next_action = "body" if action == "target" else "alias_text"
                    await prompt_for(message, state, next_action, target=text)
                    raise ApplicationHandlerStop
                if action == "body":
                    joke_id = await asyncio.to_thread(store.add, target or None, text)
                    result, markup = f"Добавлен прикол #{joke_id}.", action_result(joke_id)
                elif action == "edit":
                    changed = await asyncio.to_thread(store.edit, joke_id, text)
                    result = f"Прикол #{joke_id} обновлён." if changed else f"Прикол #{joke_id} не найден."
                    buttons = [button("К списку", "back")]
                    if changed:
                        buttons.insert(0, button(f"Открыть #{joke_id}", f"show:{joke_id}"))
                    markup = InlineKeyboardMarkup([buttons])
                else:
                    await asyncio.to_thread(store.add_alias, target, text)
                    result, markup = "Кличка добавлена.", action_result()
            except ValueError as error:
                await message.reply_text(f"{error}\nОтветь ещё раз на исходный запрос бота.")
            except StorageError:
                log.exception("Joke menu input failed")
                await message.reply_text(RETRY)
            else:
                state.pending = None
                await message.reply_text(result, reply_markup=markup)
        raise ApplicationHandlerStop
