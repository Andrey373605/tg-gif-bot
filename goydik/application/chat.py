"""Answer a message using only domain data and injected dependencies."""
import asyncio
import logging
import re
import time
from hashlib import sha256
from dataclasses import dataclass, field

from goydik.application.cache import MediaIndex
from goydik.application.library import GifLibrary
from goydik.application.ports import GoydikError, JokeRepository, LanguageModel, Reply, StateRepository, StorageError
from goydik.domain.conversation import Conversation, continues_joke, fresh_gifs, gif_subject, question_line
from goydik.domain.dialogue import PROTECTED, ReplyPlan, intent_for, recurring_phrase, similar, words
from goydik.domain.gifs import shortlist
from goydik.domain.memory import SENSITIVE, Recall, allowed_candidate
from goydik.domain.jokes import Identity
from goydik.domain.training import matching_notes

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Question:
    chat_id: int
    message_id: int
    in_group: bool
    author: str
    text: str
    note: str | None
    caller_text: str
    mentions: list[Identity]
    replied: Identity | None
    sender: Identity | None
    topic: int | None = None
    parent: int | None = None


def fingerprint(idea):
    normalized = " ".join(sorted(words(idea))) or idea.strip().casefold()
    return sha256(normalized.encode()).hexdigest() if normalized else ""


@dataclass
class ChatService:
    model: LanguageModel
    jokes: JokeRepository
    state: StateRepository | None = None
    library: GifLibrary = field(default_factory=lambda: GifLibrary(None))
    index: MediaIndex | None = None
    learning_wake: asyncio.Event | None = None

    def __post_init__(self):
        if self.index is None:
            self.index = MediaIndex(self.state)

    @property
    def gifs(self):
        return self.library.gifs

    async def media_choices(self, memory, q, lines, style, intent, feedback, person_patterns=()):
        explicit = intent == "gif"
        if not explicit:
            if style.gifs == "нет" or intent == "sticker" or (person_patterns and not style.tease):
                return [], False
            interval = {"редко": 8, "обычно": 4, "часто": 2}[style.gifs]
            if style.gifs == "обычно":
                interval = feedback.gif_interval(intent, interval)
            if memory.since_gif.get(q.topic, interval) < interval - 1:
                return [], False

        try:
            await self.library.load(q.chat_id, refresh=explicit or bool(person_patterns))
        except StorageError:
            if str(q.chat_id) not in self.gifs.chats:
                raise
            log.warning("Using cached GIF descriptions after refresh failed")
        available = [gif for gif in reversed(self.gifs.choices(q.chat_id))
                     if gif["about"].strip() and not style.blocked(gif["about"])]
        if not explicit:
            available = [gif for gif in available if feedback.gif_score(gif["uid"]) > -0.3]
        choices = fresh_gifs(available, q.text, lines)
        if not choices and not explicit and not person_patterns:
            choices = fresh_gifs(available, q.text, lines[-2:])
        # A mention on someone else's message keeps the GIF request in caller_text.
        query = q.caller_text or q.text
        if q.text != query:
            lines = [*lines, "Реплика: " + q.text]
        elif q.note and q.parent:
            lines = [*lines, "Ответ: " + q.note]
        ranked, matched = shortlist(choices, query, intent, lines, feedback, person_patterns)
        if explicit and not matched and len(choices) < len(available):
            # A direct request can repeat a specific GIF, but never echo the incoming one.
            all_choices = fresh_gifs(available, q.text, [])
            retry, exact = shortlist(all_choices, query, intent, lines, feedback, person_patterns)
            if exact or not ranked:
                return retry, exact
        return ranked, matched

    async def answer(self, memory: Conversation, q: Question) -> Reply | None:
        intent = intent_for(q.caller_text or q.text)
        if intent == "bait":
            log.info("chat.silence reason=bait")
            memory.forget(q.message_id)
            return None
        if q.note:
            subject = intent_for(q.text)
            if intent == "banter" or subject in {"serious", "support"}:
                intent = subject
        gif_context = ""
        if q.in_group and not q.mentions and intent in {"banter", "laugh", "tease"}:
            if q.replied and q.note:
                gif_context = gif_subject(q.text)
            elif continues_joke(q.caller_text):
                gif_context = memory.recent_subject(q.message_id, q.topic, q.parent)
        context = await asyncio.to_thread(
            self.jokes.context_details, q.caller_text, q.mentions, q.replied, q.sender,
            chat_id=q.chat_id, subject=q.text, gif_context=gif_context,
        )
        target = context.target_id
        if not target and not q.mentions and not context.person:
            person = q.replied or q.sender
            target = person.telegram_id if person else 0
        sender_id = q.sender.telegram_id if q.sender else None
        recall = await asyncio.to_thread(self.state.recall, q.chat_id, target) if self.state else Recall()
        style = recall.style
        if intent not in PROTECTED and style.blocked(f"{q.text} {q.caller_text} {gif_context}"):
            intent = "question"
        safe = intent in PROTECTED
        want_gif = intent == "gif"
        lines = list(memory.private)
        choices, stickers, prefer = [], [], False
        if q.in_group:
            lines = memory.lines(q.message_id, topic=q.topic, parent=q.parent, query=q.text + " " + q.caller_text,
                                 participants={i for i in (sender_id, target) if i})
            if not safe:
                stickers = memory.stickers(q.topic, q.message_id)
                choices, prefer = await self.media_choices(
                    memory, q, lines, style, intent, recall.feedback, context.person_patterns,
                )

        if want_gif and not choices:
            log.info("chat.fallback reason=no_gif_candidates group=%s", q.in_group)
            if q.in_group and any(not g["about"].strip() for g in self.gifs.choices(q.chat_id)):
                return Reply("Пока нет подходящей гифки с описанием. Попробуй чуть позже.", intent="gif")
            return Reply("Пока нет подходящих гифок. Кинь одну в чат, и я смогу её использовать." if q.in_group
                         else "Я собираю гифки только в группах.", intent="gif")
        can_suggest = bool(sender_id and not q.replied and not SENSITIVE.search(q.text))
        use_jokes = not safe and style.tease > 0 and not style.blocked(context.text)
        learned = []
        group_style, group_facts, lore = {}, [], {}
        explain = intent == "question" and bool(re.search(
            r"\b(?:что (?:значит|означает|такое|за (?:мем|прикол))|объясни (?:мем|прикол|шутку))\b",
            q.caller_text or q.text, re.I,
        ))
        if q.in_group and (not safe or intent == "question"):
            query = q.text
            if continues_joke(q.caller_text) and not q.note:
                query = memory.recent_subject(q.message_id, q.topic, q.parent) or query
            if not style.blocked(query):
                group_facts = recall.shared_context(query)
                if not safe:
                    group_style = recall.shared_style()
                if not safe or explain:
                    hints = matching_notes(recall.learned, query, humor=use_jokes, topic=q.topic, explain=explain)
                    learned = [line for line in hints if not style.blocked(line)]
                    lore = recall.vocabulary(query, int(time.time()), explain=explain)
        elif not q.in_group and not safe:
            lore = recall.vocabulary(q.text, int(time.time()))
        plan = ReplyPlan(
            intent=intent, target_id=target, style=style, stickers=stickers, feedback=recall.feedback,
            joke_ids=context.joke_ids if use_jokes else (),
            memories=recall.relevant(q.text) if intent not in {"serious", "technical"} else [],
            learned=learned, lore=lore, group_style=group_style, group_facts=group_facts,
            previous=list(memory.ideas.get(q.topic, ())), group=q.in_group, prefer_gif=prefer,
            suggest=can_suggest and target == sender_id and style.suggestions and (not safe or intent == "support"),
            suggest_lore=can_suggest and not safe and q.in_group and recurring_phrase(q.text, lines),
        )
        log.info("chat.plan intent=%s history=%s jokes=%s facts=%s learned=%s lore=%s gifs=%s prefer_gif=%s "
                 "stickers=%s fingerprints=%s", intent, len(lines), len(plan.joke_ids), len(plan.memories),
                 len(learned), len(plan.lore), len(choices), prefer, len(stickers), len(recall.fingerprints))

        async def generate():
            try:
                reply = await self.model.ask(
                    q.author, q.text, lines=lines, gifs=choices, note=q.note, want_gif=want_gif,
                    joke_context=context.text if use_jokes else "", plan=plan,
                )
            except GoydikError:
                if not want_gif:
                    raise
                log.info("chat.fallback reason=gif_model_error")
                reply = Reply("")
            return select_format(reply, plan, choices) if reply is not None else None

        def repeated(reply):
            if not reply or not reply.idea or safe:
                return False
            return fingerprint(reply.idea) in recall.fingerprints or any(
                similar(reply.idea, old) for old in plan.previous
            )

        reply = await generate()
        retried = repeated(reply)
        if retried:
            log.info("chat.retry reason=repeated_idea")
            plan.previous.append(reply.idea)
            reply = await generate()
            if repeated(reply):
                reply = Reply("понял", action="reaction", reaction="👍") if q.in_group else Reply("понял")
        if reply is None:
            log.info("chat.silence reason=model")
            memory.forget(q.message_id)
            return None
        if not q.in_group:
            memory.exchange(question_line(q.author, q.text, q.note), reply.text)
        used = tuple(i for i in reply.used_joke_ids if i in plan.joke_ids)[:1]
        return reply._replace(
            retried=retried, intent=plan.intent,
            used_joke_ids=used, tags=dict(context.tags).get(used[0], "") if used else "",
            lore_id=reply.lore_id if reply.lore_id in plan.lore else 0,
            memory_candidate=allowed_candidate(plan, reply.memory_candidate),
        )

    async def delivered(self, memory, chat, topic, message, reply, elapsed_ms=None, example=None):
        memory.delivered(topic, reply.gif, reply.idea)
        await self.record(chat, message, reply, elapsed_ms, example)

    async def record(self, chat, message, reply, elapsed_ms, example=None):
        if not self.state:
            return
        try:
            saved = await asyncio.to_thread(
                self.state.record, chat, message, next(iter(reply.used_joke_ids), None),
                reply.lore_id, fingerprint(reply.idea), reply.tags, action=reply.action, intent=reply.intent,
                tone=reply.tone, uid=reply.gif["uid"] if reply.gif else "",
                elapsed_ms=elapsed_ms, retried=reply.retried, example=example,
            )
            if saved is not False and example and self.learning_wake is not None:
                self.learning_wake.set()
        except StorageError:
            log.error("db.delivery unconfirmed message=%s action=%s example=%s elapsed_ms=%s",
                      message, reply.action, example is not None, elapsed_ms)

    async def describe_gif(self, chat_id, file_id, uid, size, mime_type, hint, download, *, existing=False):
        return await self.library.describe(self.model, chat_id, file_id, uid, size, mime_type, hint, download,
                                           existing=existing)

    async def describe_photo(self, chat_id, file_id, uid, hint, download):
        # A caption is already in the current message. Keep it out of persistent metadata.
        async with self.library.lock_for("photo", chat_id, uid):
            saved = await self.index.get(chat_id, "photo", uid)
            if saved:
                stored_id, about = saved
                if stored_id != file_id:
                    await self.index.put(chat_id, "photo", uid, file_id, about)
                return about
            about = await self.model.describe_photo(await download(file_id), "image/jpeg", "")
            if not SENSITIVE.search(about):
                await self.index.put(chat_id, "photo", uid, file_id, about)
            else:
                log.info("db.filter media_cache kind=photo reason=sensitive")
            return about


def select_format(reply, plan, choices):
    if plan.intent == "gif":
        if reply.gif not in choices and not plan.prefer_gif:
            return Reply("Подходящей гифки в коллекции пока нет.", intent="gif")
        selected = reply.gif if reply.gif in choices else choices[0]
        alternatives = ()
        if plan.prefer_gif:
            alternatives = tuple(item for item in choices if item["uid"] != selected["uid"])[:2]
        return Reply(reply.text if reply.gif == selected else "", selected, action="gif", intent="gif",
                     alternatives=alternatives)
    if plan.intent == "sticker" and plan.stickers:
        return Reply("", sticker=reply.sticker or plan.stickers[-1]["id"], action="sticker")
    if plan.prefer_gif and choices and not reply.gif and reply.intent not in PROTECTED:
        return Reply("", choices[0], action="gif", intent=plan.intent, memory_candidate=reply.memory_candidate)
    return reply
