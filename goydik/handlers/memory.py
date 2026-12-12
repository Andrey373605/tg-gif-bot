"""Telegram controls for voluntary personal memory, preferences and group lore."""
import asyncio
import logging
import secrets
import re
from dataclasses import dataclass, field
from datetime import datetime

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.ext import ApplicationHandlerStop

from goydik.application.cache import MediaIndex
from goydik.application.ports import StateRepository, StorageError
from goydik.domain.memory import KINDS, LOCAL, SENSITIVE, infer_kind, short

log = logging.getLogger(__name__)
COMMANDS = ("scope", "remember", "memory", "forget", "forgetme", "lore", "style", "done")
RETRY = "Не получилось обратиться к памяти. Попробуй позже."
LORE_HELP = "/lore add название | значение | когда применять | когда не стоит\n/lore del номер"
STYLE_HELP = (
    "Меняй по одному параметру. Например /style имя Саша или /style стоп работа, деньги. "
    "Для очистки текстового поля укажи минус.\n"
    "/style подколы 0–10 · /style темы … · /style юмор …\n"
    "/style гифки нет|редко|обычно|часто"
)


@dataclass
class Draft:
    chat: int
    owner: int
    kind: str
    body: str
    target: int | None = None
    edit_prompt: int = 0
    editor: int = 0
    busy: bool = False


def number(text):
    if not text.isascii() or not text.isdecimal() or len(text) > 18 or int(text) < 1:
        raise ValueError("Укажи положительный номер.")
    return int(text)


def parts(body):
    fields = [part.strip() for part in body.split("|")]
    if len(fields) != 4 or not all(fields):
        raise ValueError(LORE_HELP)
    return [short(value, limit) for value, limit in zip(fields, (48, 120, 80, 80))]


def person(msg):
    user = msg.from_user
    if msg.sender_chat or not user or user.is_bot:
        raise ValueError("Напиши от своего аккаунта.")
    return user.id


def display_style(style):
    return (
        f"Обращение — {style.name or 'по умолчанию'}\nПодколы — {style.tease}/10\n"
        f"Темы — {style.interests or '—'}\nЮмор — {style.humor or '—'}\n"
        f"Стоп-темы — {style.avoid or '—'}\nГифки — {style.gifs}\n\n{STYLE_HELP}"
    )


def emoji_key(reaction):
    if emoji := getattr(reaction, "emoji", None):
        return emoji
    if custom := getattr(reaction, "custom_emoji_id", None):
        return "custom:" + custom
    return str(reaction.type)


def reaction_score(emojis):
    return -1 if emojis & {"👎", "💩"} else int(bool(emojis & {"🤣", "😂", "😁", "🔥", "👍", "❤", "❤️"}))


@dataclass
class MemoryHandlers:
    store: StateRepository
    index: MediaIndex | None = None
    drafts: dict[str, Draft] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def reaction(self, update, context):
        if counts := update.message_reaction_count:
            changed = int(counts.date.timestamp())
            items = [{"emojis": [emoji], "count": entry.total_count, "score": reaction_score({emoji}),
                      "changed": changed, "anonymous": True}
                     for entry in counts.reactions if entry.total_count > 0 for emoji in (emoji_key(entry.type),)]
            try:
                saved = await asyncio.to_thread(self.store.reaction_counts, counts.chat.id, counts.message_id,
                                                items, changed, update.update_id)
                if saved:
                    log.info("Saved anonymous reaction counts for message %s", counts.message_id)
            except StorageError:
                log.warning("Could not save anonymous reaction counts", exc_info=True)
            return
        change = update.message_reaction
        if not change or (change.user and change.user.is_bot):
            return
        actor = change.user or change.actor_chat
        if not actor:
            return
        emojis = {emoji_key(r) for r in change.new_reaction}
        try:
            saved = await asyncio.to_thread(self.store.vote, change.chat.id, change.message_id, actor.id,
                                            reaction_score(emojis), emojis=emojis,
                                            changed=int(change.date.timestamp()), seq=update.update_id)
            if saved:
                log.info("Saved reaction update for message %s", change.message_id)
            else:
                log.debug("Reaction has no matching bot message or was superseded (%s)", change.message_id)
        except StorageError:
            log.warning("Could not save reaction", exc_info=True)

    async def observe_event(self, update, context):
        msg = update.message
        text = msg.text
        if (not text or len(text) > 230 or text.startswith("/") or msg.sender_chat or msg.reply_to_message
                or msg.forward_origin or not msg.from_user or msg.from_user.is_bot or msg.has_protected_content
                or context.bot.username.lower() in text.lower() or SENSITIVE.search(text)
                or not re.search(r"\b(у меня|я |обещаю|завтра (?:собес|экзамен|защита)|люблю |увлекаюсь)", text, re.I)):
            return
        kind = infer_kind(text)
        if kind == "факт":
            return
        owner = msg.from_user.id
        if any(d.owner == owner and d.chat == msg.chat_id for d in self.drafts.values()):
            return
        try:
            style = await asyncio.to_thread(self.store.style, msg.chat_id, owner)
        except StorageError:
            log.warning("Could not load preferences")
            return
        if style.suggestions and not style.blocked(text):
            await self.propose(msg, owner, kind, text)

    async def scope(self, msg, context, args):
        if not args:
            known = await asyncio.to_thread(self.store.groups)
            active = context.user_data.get("target_chat", "личка")
            await msg.reply_text(f"Сейчас — {active}\n/scope -1001234567890 — выбрать группу\n"
                                 "/scope me — личка\nИзвестные группы\n" +
                                 ("\n".join(map(str, known)) or "Пока нет записей."))
        elif args == "me":
            context.user_data.pop("target_chat", None)
            await msg.reply_text("Выбрана личка.")
        elif re.fullmatch(r"-[1-9][0-9]{0,17}", args):
            context.user_data["target_chat"] = int(args)
            await msg.reply_text(f"Выбрана группа {args}. /style меняет стиль всей группы. "
                                 "Приколы и отчёты общие. /scope me — личка.")
        else:
            raise ValueError("Укажи отрицательный ID группы или /scope me.")

    async def command(self, update, context):
        msg = update.message
        command = msg.text.split()[0].split("@")[0][1:].lower()
        args = " ".join(context.args).strip()
        key, _, value = args.partition(" ")
        key = key.lower()
        chat = context.user_data.get("target_chat", msg.chat_id)
        try:
            owner = person(msg)
            if command == "scope":
                await self.scope(msg, context, args)
            elif command == "style":
                style_owner = 0 if chat != msg.chat_id else owner
                style = await asyncio.to_thread(self.store.style, chat, style_owner, key or None, value)
                await msg.reply_text(f"Чат {chat}\n" + display_style(style))
            elif command == "memory":
                if args in ("on", "off"):
                    if chat != msg.chat_id:
                        raise ValueError("Автопредложения доступны только для лички. Используй /scope me.")
                    await asyncio.to_thread(self.store.style, chat, owner, "память", args)
                    await msg.reply_text("Предложения памяти " + ("включены." if args == "on" else "выключены."))
                    return
                page = number(args) - 1 if args else 0
                facts = await asyncio.to_thread(self.store.facts, chat, owner, page)
                style = await asyncio.to_thread(self.store.style, chat, owner)
                lines = [f"Твоя память в этом чате · стр. {page + 1}"]
                for fact in facts[:8]:
                    expiry = datetime.fromtimestamp(fact.expires, LOCAL).strftime("%d.%m %H:%M") if fact.expires else ""
                    lines.append(f"#{fact.id} {fact.render()}" + (f" (до {expiry})" if expiry else ""))
                if not facts:
                    lines.append("Здесь пока нет записей.")
                if len(facts) > 8:
                    lines.append(f"Дальше — /memory {page + 2}")
                lines.append("Предложения памяти " + ("включены" if style.suggestions else "выключены"))
                lines.append("/memory on или /memory off · /remember текст · /forget номер · /done номер · /forgetme")
                if chat != msg.chat_id:
                    lines.append(f"Ответы с этими записями видны группе {chat}.")
                await msg.reply_text("\n".join(lines))
            elif command == "remember":
                source = msg.reply_to_message
                kind = key if key in KINDS else ""
                body = value if kind else args
                if source and not body:
                    if source.chat_id != msg.chat_id:
                        raise ValueError("Выбери сообщение в этом чате.")
                    owner = person(source)
                    body = source.text or source.caption or ""
                if not body or body.startswith("/"):
                    raise ValueError("Ответь /remember на реплику или напиши /remember [тип] текст.\n"
                                     "Типы — " + ", ".join(KINDS))
                await self.propose(msg, owner, kind or infer_kind(body), body, target=chat)
            elif command == "forgetme":
                await self.propose(msg, owner, "erase", "", target=chat)
            elif command in ("forget", "done"):
                promise = command == "done"
                removed = await asyncio.to_thread(self.store.forget, chat, owner, number(args), promise=promise)
                missing = "У тебя нет такого обещания." if promise else "У тебя нет такой записи."
                await msg.reply_text("Готово, запись удалена." if removed else missing)
            elif command == "lore":
                if chat >= 0:
                    raise ValueError("Сначала выбери группу через /scope.")
                if key == "add":
                    parts(value)
                    await self.propose(msg, owner, "мем", value, target=chat)
                elif key == "del":
                    removed = await asyncio.to_thread(self.store.delete_meme, chat, number(value))
                    await msg.reply_text("Мем удалён." if removed else "Такого мема нет.")
                else:
                    page = number(args) - 1 if args else 0
                    rows = await asyncio.to_thread(self.store.memes, chat, page)
                    lines = ["Мемы чата", LORE_HELP]
                    for meme in rows[:6]:
                        last = datetime.fromtimestamp(meme.last_used, LOCAL).strftime("%d.%m") if meme.last_used else "—"
                        lines.append(f"#{meme.id} {meme.render()}\nПопулярность {meme.popularity} · последнее применение {last}")
                    if len(rows) > 6:
                        lines.append(f"Дальше — /lore {page + 2}")
                    await msg.reply_text("\n\n".join(lines))
        except ValueError as error:
            await msg.reply_text(str(error))
        except StorageError:
            await msg.reply_text(RETRY)

    async def suggest(self, msg, candidate):
        try:
            kind, body = candidate["kind"], candidate["body"]
            if kind not in KINDS and kind != "мем":
                return
            if msg.has_protected_content or msg.forward_origin:
                return
            if any(d.chat == msg.chat_id and d.owner == person(msg) for d in self.drafts.values()):
                return
            if SENSITIVE.search(body + " " + (msg.text or msg.caption or "")):
                return
            if kind == "мем" and msg.chat.type == ChatType.PRIVATE:
                return
            await self.propose(msg, person(msg), kind, body)
        except (ValueError, KeyError, TypeError):
            return

    async def propose(self, msg, owner, kind, body, *, target=None):
        if kind == "мем":
            parts(body)
            text = f"Новый мем для словаря группы? Подтверждает администратор.\n{body}"
        elif kind == "erase":
            text = "Удалить твои записи, примеры обучения, оценки и личные настройки в этом чате? Общие мемы и админская база приколов останутся."
        else:
            body = short(body)
            author = "автор"
            if owner != msg.from_user.id and msg.reply_to_message:
                author = getattr(msg.reply_to_message.from_user, "full_name", "") or author
            text = (f"Запомнить в этом чате? Подтвердить может только {author}.\n{kind.capitalize()} — {body}\n"
                    "Запись может появляться в ответах здесь. Не сохраняй личные секреты.")
        token = secrets.token_hex(8)
        if target and target != msg.chat_id:
            text = f"Группа {target}\n" + text
        self.drafts[token] = Draft(msg.chat_id, owner, kind, body, target=target or msg.chat_id)
        asyncio.get_running_loop().call_later(900, self.drafts.pop, token, None)
        actions = [("Удалить всё", "yes")] if kind == "erase" else [("Запомнить", "yes"), ("Изменить", "edit")]
        actions.append(("Отмена", "no"))
        buttons = [InlineKeyboardButton(label, callback_data=f"mem:{token}:{op}") for label, op in actions]
        await msg.reply_text(text, reply_markup=InlineKeyboardMarkup([buttons]))

    async def callback(self, update, context):
        query = update.callback_query
        _, token, action = query.data.split(":")
        user, chat = query.from_user.id, query.message.chat.id
        draft = self.drafts.get(token)
        if not draft or draft.chat != chat:
            await query.answer("Подтверждение устарело.", show_alert=True)
            return
        allowed = user == draft.owner
        chat = draft.target
        if not allowed:
            await query.answer("Это действие доступно автору записи или модератору мемов.", show_alert=True)
            return
        if (draft.kind == "erase" and action == "edit") or draft.busy or draft.edit_prompt or self.drafts.get(token) is not draft:
            await query.answer("Эта заявка уже обрабатывается.")
            return
        draft.busy = True
        try:
            await query.answer()
            if action == "edit":
                prompt = await query.message.reply_text("Пришли новую формулировку ответом на это сообщение.",
                                                        reply_markup=ForceReply())
                draft.edit_prompt, draft.editor = prompt.message_id, user
                await query.edit_message_text("Жду исправление. Заявка действует 15 минут.")
                return
            async with self.lock:
                if self.drafts.get(token) is not draft:
                    return
                if action == "no":
                    text = "Отменено."
                elif draft.kind == "erase":
                    await asyncio.to_thread(self.store.forget, chat, user)
                    if self.index and chat == user:
                        self.index.clear(chat)
                    for key, pending in list(self.drafts.items()):
                        if pending.target == chat and pending.owner == user:
                            self.drafts.pop(key, None)
                    local = context.chat_data if chat == draft.chat else context.application.chat_data.get(chat)
                    if local:
                        memory = local.conversation
                        memory.private.clear()
                        memory.ideas.clear()
                        for line in list(memory.recent):
                            if line.user_id == user:
                                memory.forget(line.id)
                    text = "Твои записи и настройки в этом чате удалены."
                elif draft.kind == "мем":
                    item = await asyncio.to_thread(self.store.add_meme, chat, *parts(draft.body))
                    text = f"Мем #{item} сохранён. /lore"
                else:
                    item = await asyncio.to_thread(self.store.add_fact, chat, user, draft.kind, draft.body)
                    text = f"Запомнил #{item}. Удалить — /forget {item}"
                self.drafts.pop(token, None)
            await query.edit_message_text(text)
        except StorageError:
            await query.message.reply_text(RETRY)
        finally:
            draft.busy = False

    async def edited_text(self, update, context):
        msg = update.message
        if not msg.reply_to_message or not self.drafts or not msg.from_user:
            return
        for key, draft in list(self.drafts.items()):
            if (draft.chat == msg.chat_id and draft.editor == msg.from_user.id
                    and draft.edit_prompt == msg.reply_to_message.message_id):
                try:
                    await self.propose(msg, draft.owner, draft.kind, msg.text, target=draft.target)
                except ValueError as error:
                    await msg.reply_text(str(error))
                else:
                    self.drafts.pop(key, None)
                raise ApplicationHandlerStop
