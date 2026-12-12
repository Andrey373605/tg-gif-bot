"""Prepare a group summary and advance the checkpoint only after delivery."""
import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime

from goydik.application.ports import GoydikError, GroupSource, GroupUnavailable, LanguageModel, RestrictedHistory
from goydik.domain.history import FIRST_LOOKBACK, MAX_MESSAGES, History

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SummaryRequest:
    chat_id: int
    supergroup: bool
    topic: int | None
    author_id: int | None
    before: int
    now: datetime
    count: int | None = None
    start_at: int | None = None


@dataclass
class SummarySession:
    """One per chat. Fetches are serialized, independent summaries may run in parallel."""
    history: History = field(default_factory=History)
    in_progress: set[tuple[int | None, int | None]] = field(default_factory=set)
    backfill_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class SummaryService:
    model: LanguageModel
    groups: GroupSource | None

    @asynccontextmanager
    async def prepare(self, session: SummarySession, request: SummaryRequest):
        """Yield the outgoing message. Delivery failure leaves the checkpoint untouched."""
        key = request.topic, request.author_id
        if key in session.in_progress:
            yield "Твой пересказ ещё готовится."
            return

        session.in_progress.add(key)
        try:
            entries, notice = await self._entries(session, request)
            if not entries:
                yield notice or "В этом промежутке новых сообщений пока нет."
                return
            try:
                summary = await self.model.summarize([(entry.author, entry.text) for entry in entries])
            except GoydikError:
                summary = None
            except Exception:
                log.exception("briefly failed")
                summary = None
            if not summary:
                yield "Не получилось сделать пересказ. Попробуй /briefly позже."
                return

            count = request.count
            if count is not None and len(entries) < count:
                heading = f"Кратко по переписке ({len(entries)} из {count} запрошенных сообщений)"
            else:
                heading = f"Кратко по переписке ({len(entries)} сообщ.)"
            if entries[-1].date < request.now - FIRST_LOOKBACK:
                heading += "\nПоследнее сообщение в пересказе было больше суток назад."
            if notice:
                heading += f"\n{notice} В сводке только уже полученные сообщения."
            yield f"{heading}\n\n{summary}"
            if request.author_id is not None and count is None and not notice:
                session.history.mark_summarized(key, entries[-1].id)
        finally:
            session.in_progress.discard(key)

    async def _entries(self, session: SummarySession, request: SummaryRequest):
        topic, author_id = request.topic, request.author_id
        count, start_at = request.count, request.start_at
        scope = dict(topic_id=topic, author_id=author_id, before=request.before,
                     now=request.now, start_at=start_at, count=count)
        history = session.history
        async with session.backfill_lock:
            entries = history.select(**scope)
            if topic in history.backfilled_topics or (count is not None and len(entries) >= count):
                return entries, ""
            live_roster = self.groups
            if not request.supergroup:
                return entries, "" if entries else "Telegram выдаёт старую переписку через эту команду в супергруппах."
            if live_roster is None:
                return entries, "" if entries else "Для загрузки истории нужны ключи Telegram, которые используются для /all."

            try:
                result = await live_roster.recent_messages(
                    request.chat_id, topic_id=topic, before=request.before, start_at=start_at, author_id=author_id,
                    limit=count or MAX_MESSAGES,
                )
            except RestrictedHistory:
                return entries, "Telegram ограничивает доступ к истории. Ответь /briefly на первое пропущенное сообщение."
            except GroupUnavailable as error:
                log.warning("Could not load /briefly history for %s (%s)", request.chat_id, type(error).__name__)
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
