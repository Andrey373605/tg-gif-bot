#!/usr/bin/env python3
"""Compose the bot and run polling or a webhook. See README.md for configuration."""
import asyncio
import hashlib
import logging
import os

from telegram import Update
from telegram.ext import Application, ContextTypes

from goydik.adapters import media
from goydik.adapters.analytics import AnalyticsStore
from goydik.adapters.state import StateStore
from goydik.adapters.training import TrainingStore
from goydik.application.cache import MediaIndex
from goydik.application.chat import ChatService
from goydik.application.consolidation import Consolidator
from goydik.application.library import GifLibrary
from goydik.application.media import MediaService
from goydik.application.metrics import ModelMetrics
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


def build_app(token, *, env=None):
    env = os.environ if env is None else env
    store = store_from_env(env)
    groups = roster_from_env(token, env)
    reports = AnalyticsStore(store)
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
    state = StateStore(store)
    index = MediaIndex(state)
    chat = ChatService(model, store, state, GifLibrary(state), index) if model else None
    summaries = SummaryService(model, groups) if model else None
    chat_handlers = ChatHandlers(chat, basic, MemoryHandlers(state, index))
    training_store = TrainingStore(store)
    learn_humor = model is not None and env.get("GOYDIK_GROUP_LEARNING", "on").strip().lower() not in {
        "off", "false", "0",
    }
    background = []

    async def startup(app):
        await asyncio.to_thread(store.initialize)
        if model is not None:
            await metrics.restore()
        await set_commands(app)
        if chat is not None:
            background.append(asyncio.create_task(chat_handlers.backfill(app.bot), name="gif-description-backfill"))
            def windows():
                return [(chat, data.humor) for chat, data in app.chat_data.items() if chat < 0 and data.humor.samples]

            worker = Consolidator(training_store, model)
            background.append(asyncio.create_task(worker.run(windows if learn_humor else None),
                                                  name="learning-consolidation"))

    async def stop_workers(app):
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

    app = (
        Application.builder().token(token).post_init(startup).post_stop(stop_workers).post_shutdown(shutdown)
        .context_types(ContextTypes(chat_data=ChatState)).concurrent_updates(4).build()
    )
    register(app, basic=basic, admin=admin, media=MediaHandlers(MediaService(media), index),
             reports=AnalyticsHandlers(admin, reports, metrics, model),
             exports=ExportHandlers(admin, training_store),
             group=GroupHandlers(groups, summaries, learn_humor), chat=chat_handlers)
    return app


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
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
