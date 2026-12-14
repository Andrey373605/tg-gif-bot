#!/usr/bin/env python3
"""Compose the bot and run polling or a webhook. See README.md for configuration."""
import asyncio
import hashlib
import logging
import os
import time
import traceback
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from telegram import Update
from telegram.ext import Application, ContextTypes

from goydik.adapters import media
from goydik.adapters.analytics import AnalyticsStore
from goydik.adapters.outbox import QueuedState
from goydik.adapters.state import StateStore
from goydik.adapters.training import TrainingStore
from goydik.application.cache import MediaIndex
from goydik.application.chat import ChatService
from goydik.application.consolidation import BATCH_SIZE, MAX_BATCH_SIZE, MIN_AGE_SECONDS, Consolidator
from goydik.application.library import GifLibrary
from goydik.application.media import MediaService
from goydik.application.metrics import ModelMetrics
from goydik.application.ports import StorageError
from goydik.application.summaries import SummaryService
from goydik.config import model_from_env, roster_from_env, store_from_env
from goydik.handlers.analytics import AnalyticsHandlers
from goydik.handlers.chat import ChatHandlers
from goydik.handlers.common import BasicHandlers, ChatState
from goydik.handlers.export import ExportHandlers
from goydik.handlers.groups import GroupHandlers
from goydik.handlers.joke_admin import JokeAdmin
from goydik.handlers.media import MediaHandlers
from goydik.handlers.memory import MemoryHandlers
from goydik.handlers.routes import register, set_commands

log = logging.getLogger(__name__)
trace = ContextVar("trace", default="-")


class TraceFilter(logging.Filter):
    def filter(self, record):
        record.trace = trace.get()
        return True


class BotApplication(Application):
    __slots__ = ()

    async def process_update(self, update):
        # Child tasks and asyncio.to_thread inherit the same ID even under concurrent updates.
        token = trace.set(uuid4().hex[:12])
        try:
            await super().process_update(update)
        finally:
            trace.reset(token)


def report_worker_exit(task):
    if not task.cancelled() and (error := task.exception()):
        frame = traceback.extract_tb(error.__traceback__)[-1]
        log.error("worker.failed name=%s error=%s function=%s line=%s",
                  task.get_name(), type(error).__name__, frame.name, frame.lineno)


def build_app(token, *, env=None):
    env = os.environ if env is None else env
    store = store_from_env(env)
    groups = roster_from_env(token, env)
    reports = AnalyticsStore(store)
    directory = env.get("GOYDIK_OUTBOX_DIR")
    if store.turso_url or directory:
        folder = Path(directory) if directory else Path(__file__).parent / ".goydik-outbox"
        # Scope the file to the destination and bot ID, independent of token rotation.
        destination = store.turso_url or str(store.path.resolve())
        key = hashlib.sha256(f"{token.partition(':')[0]}|{destination}".encode()).hexdigest()[:24]
        state = QueuedState(store, folder / f"{key}.sqlite3", reports)
        metrics = ModelMetrics(state)
    else:
        state = StateStore(store)
        metrics = ModelMetrics(reports)
    model = model_from_env(env, metrics=metrics)
    admin_chat = env.get("ADMIN_CHAT_ID")
    # A group or channel configured for incident reports is never a user identity.
    account = env.get("ADMIN_USER_ID", "").strip()
    if not account:
        account = next((value.strip() for value in (env.get("JOKE_ADMIN_CHAT_ID"), admin_chat)
                        if value and value.strip().isdecimal()), None)
    admin = JokeAdmin(store, account)
    basic = BasicHandlers(admin, admin_chat)
    index = MediaIndex(state)
    chat = ChatService(model, store, state, GifLibrary(state), index) if model else None
    summaries = SummaryService(model, groups) if model else None
    chat_handlers = ChatHandlers(chat, basic, MemoryHandlers(state, index))
    training_store = TrainingStore(store)
    learn_humor = model is not None and env.get("GOYDIK_GROUP_LEARNING", "on").strip().lower() not in {
        "off", "false", "0",
    }
    background = []
    worker = Consolidator(training_store, model) if model is not None else None
    if chat:
        chat.learning_wake = worker.wake

    async def replay():
        while True:
            try:
                last, _ = await asyncio.to_thread(state.drain)
                if last is not None:
                    if worker:
                        worker.wake.set()
                    continue
            except StorageError:
                log.error("outbox.retry_failed")
            await asyncio.sleep(5)

    async def report_rows():
        while True:
            try:
                await asyncio.to_thread(store.cleanup, int(time.time()))
                await asyncio.to_thread(store.log_counts)
                queue = await asyncio.to_thread(reports.queue_stats, BATCH_SIZE, MIN_AGE_SECONDS)
                log.info("db.queue min_size=%s max_size=%s %s", BATCH_SIZE, MAX_BATCH_SIZE,
                         " ".join(f"{key}={value}" for key, value in queue._asdict().items()))
            except StorageError:
                log.warning("db.report incomplete")
            await asyncio.sleep(30 * 60)

    async def startup(app):
        started = time.monotonic()
        await asyncio.to_thread(store.initialize)
        if isinstance(state, QueuedState):
            await asyncio.to_thread(state.initialize_queue)
            if not directory:
                log.warning("outbox.default_path requires persistent filesystem to survive host replacement")
        if model is not None:
            await metrics.restore()
        await set_commands(app)
        log.info("bot.ready backend=%s model=%s group_learning=%s startup_ms=%d",
                 "turso" if store.turso_url else "sqlite", model is not None, learn_humor,
                 (time.monotonic() - started) * 1000)
        background.append(asyncio.create_task(report_rows(), name="database-counts"))
        if isinstance(state, QueuedState):
            background.append(asyncio.create_task(replay(), name="database-replay"))
        if chat is not None:
            background.append(asyncio.create_task(chat_handlers.backfill(app.bot), name="gif-description-backfill"))
            def windows():
                return [(chat, data.humor) for chat, data in app.chat_data.items() if chat < 0 and data.humor.samples]

            background.append(asyncio.create_task(worker.run(windows if learn_humor else None),
                                                  name="learning-consolidation"))
        for task in background:
            task.add_done_callback(report_worker_exit)

    async def stop_workers(app):
        if background:
            log.info("bot.stop workers=%d buffered_humor=%d pending_metrics=%d", len(background),
                     sum(len(data.humor.samples) for data in app.chat_data.values()), len(metrics.pending))
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        background.clear()

    async def shutdown(app):
        await stop_workers(app)
        try:
            if groups is not None:
                await groups.close()
        finally:
            if model is not None:
                await model.close()
            if isinstance(state, QueuedState):
                while (await asyncio.to_thread(state.drain))[0] is not None:
                    pass
                count = await asyncio.to_thread(state.pending_count)
                if count:
                    log.error("outbox.pending_at_shutdown count=%s", count)

    app = (
        Application.builder().application_class(BotApplication).token(token)
        .post_init(startup).post_stop(stop_workers).post_shutdown(shutdown)
        .context_types(ContextTypes(chat_data=ChatState)).concurrent_updates(4).build()
    )
    register(app, basic=basic, admin=admin, media=MediaHandlers(MediaService(media), index),
             reports=AnalyticsHandlers(admin, reports, metrics, model),
             exports=ExportHandlers(admin, training_store),
             group=GroupHandlers(groups, summaries, learn_humor), chat=chat_handlers)
    return app


def main():
    handler = logging.StreamHandler()
    handler.addFilter(TraceFilter())
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s trace=%(trace)s %(message)s",
                        level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    token = os.environ["BOT_TOKEN"]
    # Python 3.14 no longer creates a loop implicitly, PTB expects one
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = build_app(token)
    allowed_updates = [kind for kind in Update.ALL_TYPES if kind != Update.CHAT_MEMBER]

    webhook_url = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if webhook_url:
        # The secret path keeps strangers from posting fake updates
        path = hashlib.sha256(token.encode()).hexdigest()[:32]
        port = int(os.environ.get("PORT", 8080))
        log.info("webhook mode on port %s", port)
        app.run_webhook(
            listen="0.0.0.0", port=port, url_path=path,
            webhook_url=f"{webhook_url.rstrip('/')}/{path}",
            allowed_updates=allowed_updates,
        )
    else:
        log.info("polling mode")
        app.run_polling(allowed_updates=allowed_updates)


if __name__ == "__main__":
    main()
