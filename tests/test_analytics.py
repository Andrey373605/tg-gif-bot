import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from telegram import Update
from telegram.error import BadRequest
from telegram.request import HTTPXRequest

import bot
from goydik.adapters.analytics import AnalyticsStore
from goydik.adapters.database import JokeStore
from goydik.adapters.gemini import Gemini, PRIMARY_MODEL, PRIORITY_MODELS
from goydik.adapters.state import StateStore
from goydik.application.cache import MediaIndex
from goydik.application.chat import ChatService, Question
from goydik.application.library import GifLibrary
from goydik.application.metrics import ModelMetrics
from goydik.application.ports import Reply, StorageError
from goydik.domain.conversation import Conversation
from goydik.domain.jokes import Identity
from goydik.domain.memory import DAY
from goydik.domain.routing import Attempt
from goydik.handlers.media import MediaHandlers


class WithDatabase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = JokeStore(Path(tmp.name) / "db.sqlite3", seed=None)
        self.db.initialize()
        self.now = int(time.time())
        self.state = StateStore(self.db, lambda: self.now)
        self.stats = AnalyticsStore(self.db, lambda: self.now)

    def sample(self, model, number, outcome="ok", task="reply", ms=1000):
        return Attempt(f"{model}-{number}", self.now, task, model, ms, outcome, True, False)


class RoutingTests(WithDatabase):
    async def test_libsql_adapter_round_trip_with_local_driver(self):
        local = Mock()
        local.connect.side_effect = lambda **kwargs: sqlite3.connect(self.db.path, isolation_level=None)
        with patch.dict("sys.modules", libsql=local):
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="test")
            remote.initialize()
            state = StateStore(remote)
            state.cache(-1, "converted", "source", "sent")
            state.cache(-1, "photo", "uid", "photoID", "описание")
            state.save_animation(-1, dict(id="file", uid="anim", about="гифка"))
            state.record(-1, 1, None, 0, "", "", action="gif", intent="laugh", uid="anim")
            state.vote(-1, 1, 7, 1)
            AnalyticsStore(remote).save_attempts([self.sample("fast", 1)])
            remote.initialize()
            reports = AnalyticsStore(remote)
            self.assertEqual(reports.media_stats(), (1, 1, 1, 1))
            self.assertEqual(reports.recent_attempts()[0].model, "fast")
            self.assertEqual(reports.overview(7).positive, 1)
            self.assertEqual(StateStore(remote).cached(-1, "photo", "uid")[:2], ("photoID", "описание"))
            self.assertEqual(StateStore(remote).cached(-1, "converted", "source")[0], "sent")
            local.connect.assert_called_with(database="libsql://mock", auth_token="test", isolation_level=None)

    async def test_persistent_fast_fallback_for_each_operation(self):
        data = [self.sample("slow", 1, ms=12000), self.sample("fast", 2),
                self.sample("slow", 3, task="summary"), self.sample("fast", 4, "timeout", task="summary")]
        self.stats.save_attempts(data)
        self.stats.save_attempts(data)
        metrics = ModelMetrics(self.stats, lambda: self.now)
        await metrics.restore()
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if any(name in request.url.path for name in PRIORITY_MODELS):
                return httpx.Response(503, json={"error": {"message": "busy"}})
            part = {"text": json.dumps({"text": "да", "summary": "готово"})}
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})

        model = Gemini("test", fallbacks="slow,fast", metrics=metrics, transport=httpx.MockTransport(respond))
        self.assertEqual(model.model_order("reply"), [*PRIORITY_MODELS, "fast", "slow"])
        self.assertEqual(model.model_order("summary"), [*PRIORITY_MODELS, "slow", "fast"])
        try:
            self.assertEqual((await model.ask("Иван", "привет")).text, "да")
            self.assertEqual(await model.summarize([]), "готово")
            self.assertIn("/gemini-helium:", requests[0])
            self.assertIn("/gemini-4-hydrogen:", requests[1])
            self.assertIn("/fast:", requests[2])
            self.assertIn("/slow:", requests[3])
        finally:
            await model.close()
        self.assertEqual(sum(r.attempts for r in self.stats.model_stats(1, "all")), 8)
        primary, = [r for r in self.stats.model_stats(1, "reply") if r.model == PRIMARY_MODEL]
        self.assertEqual(primary.errors, 1)
        self.now += 8 * DAY
        self.assertEqual(metrics.order(["primary", "slow", "fast"], "reply"), ["primary", "slow", "fast"])

    async def test_racing_model_cancellation_is_not_an_error(self):
        async def respond(request):
            if PRIMARY_MODEL in request.url.path:
                await asyncio.Event().wait()
            part = {"text": json.dumps({"about": "смеётся"})}
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})

        metrics = ModelMetrics(self.stats, lambda: self.now)
        model = Gemini("test", fallbacks="fast", metrics=metrics, transport=httpx.MockTransport(respond))
        try:
            with patch("goydik.adapters.gemini.HEDGE_AFTER", .01):
                await asyncio.wait_for(model.describe_gif(b"data", "video/mp4"), 2)
        finally:
            await model.close()
        rows = {r.model: r for r in self.stats.model_stats(7, "gif")}
        self.assertEqual(rows["gemini-4-hydrogen"].parallel, 1)
        self.assertEqual(rows[PRIMARY_MODEL].errors, 0)
        self.assertEqual(rows[PRIMARY_MODEL].cancelled, 1)
        self.assertEqual([r.model for r in self.stats.recent_attempts()], ["gemini-4-hydrogen"])

    async def test_percentiles_exclude_failures_and_respect_period(self):
        self.stats.save_attempts([self.sample("a", i, ms=i * 100) for i in range(1, 21)] +
                                 [self.sample("a", 21, "429"), self.sample("a", 22, "timeout")])
        row, = self.stats.model_stats(1, "all")
        self.assertEqual((row.median, row.p95), (1000, 1900))
        self.assertEqual((row.ok, row.errors, row.throttled, row.timeouts), (20, 2, 1, 1))
        self.now += 2 * DAY
        self.assertFalse(self.stats.model_stats(1, "all"))
        self.assertTrue(self.stats.model_stats(7, "reply"))

    async def test_cold_reserve_gets_a_chance_but_never_skips_cooldown(self):
        metrics = ModelMetrics(clock=lambda: self.now)
        choices = ["primary", "fast", "untried"]
        for _ in range(8):
            metrics.observe("reply", "fast", 500, "ok", True, False)
        self.assertEqual(metrics.order(choices, "reply"), ["primary", "untried", "fast"])
        self.assertEqual(metrics.order(choices, "reply", {"untried"}), choices)
        metrics.observe("reply", "untried", 100, "invalid", True, False)
        self.assertEqual(metrics.order(choices, "reply"), choices)

    async def test_failed_flush_can_retry(self):
        broken = Mock()
        broken.save_attempts.side_effect = [StorageError(), None]
        metrics = ModelMetrics(broken)
        metrics.observe("reply", "model", 30, "ok", False, False)
        with self.assertLogs("goydik.application.metrics", level="WARNING"):
            await metrics.flush()
        self.assertEqual(len(metrics.pending), 1)
        await metrics.close()
        self.assertFalse(metrics.pending)
        self.assertEqual(broken.save_attempts.call_args_list[0], broken.save_attempts.call_args_list[1])


class FeedbackTests(WithDatabase):
    def test_forget_revokes_linked_ratings(self):
        joke = self.db.add(None, "пример")
        meme = self.state.add_meme(-1, "чайник", "новичок", "игра", "работа")
        self.state.record(-1, 1, joke, meme, "", "")
        self.state.vote(-1, 1, 7, 1)
        self.state.vote(-1, 1, 9, -1)
        self.state.forget(-1, 7)
        self.assertEqual(self.state.memes(-1)[0].popularity, 0)
        self.assertEqual(self.stats.overview(7).negative, 1)
        self.assertEqual(self.stats.overview(7).positive, 0)
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT positive_reactions,negative_reactions FROM joke_stats").fetchone(), (0, 1))

    def test_vote_changes_learning_not_just_counts(self):
        for i in (1, 2, 3):
            self.state.record(-1, i, None, 0, "", "", intent="banter", tone="поддержи разговор", elapsed_ms=1000)
            for actor in (1, 2, 3):
                self.state.vote(-1, i, actor, 1)
                self.state.vote(-1, i, actor, 1)
            weight = self.state.recall(-1, 0).feedback.tone_weight("banter", "поддержи разговор")
            self.assertEqual(weight, 1 if i < 3 else 2)
        self.assertEqual(self.stats.adaptations().tones_up, 1)
        self.assertEqual(self.state.recall(-2, 0).feedback.tone_weight("banter", "поддержи разговор"), 1)
        self.state.record(-1, 3, None, 0, "", "", action="gif")
        self.state.vote(-1, 2, 1, -1)
        self.state.vote(-1, 2, 2, 0)
        self.assertEqual(self.state.recall(-1, 1).feedback.tone_weight("banter", "поддержи разговор"), 1)
        report = self.stats.overview(7)
        self.assertEqual((report.positive, report.negative, report.rated), (7, 1, 3))
        self.assertEqual(report.actions, {"reply": 3})
        self.assertEqual(report.elapsed_ms, 1000)
        self.assertEqual(self.stats.rankings(7, "tones")[0].uses, 3)
        self.now += 31 * DAY
        self.assertTrue(self.state.recall(-1, 0).feedback.tones)
        self.assertFalse(self.stats.overview(30).actions)

    async def test_learned_gif_preferences_and_explicit_style(self):
        model = AsyncMock()
        model.ask.return_value = Reply("хаха")
        service = ChatService(model, self.db, self.state, GifLibrary(self.state))
        for uid in ("good", "bad"):
            await service.library.save(-1, uid, uid, 20, "video/mp4", "смеётся")
        for i in range(3):
            self.state.record(-1, i + 1, None, 0, "", "", action="gif", intent="laugh", uid="bad")
            self.state.vote(-1, i + 1, 1, -1)
        self.assertEqual(self.state.recall(-1, 1).feedback.gif_interval("laugh", 4), 6)
        self.assertEqual(self.stats.adaptations(), (0, 0, 0, 1, 1))

        async def ask(text):
            question = Question(-1, 22, True, "Олег", text, None, text, [], None, Identity("Олег", telegram_id=1))
            return await service.answer(Conversation(), question)

        self.assertEqual((await ask("ахахах")).gif["uid"], "good")
        self.assertEqual(len(model.ask.await_args.kwargs["gifs"]), 1)
        self.state.style(-1, 1, "гифки", "нет")
        self.assertFalse((await ask("ахаха")).gif)
        self.assertEqual((await ask("кинь гифку")).gif["uid"], "good")
        self.assertEqual(len(model.ask.await_args.kwargs["gifs"]), 2)
        self.assertFalse((await ask("мне плохо")).gif)

    def test_legacy_delivery_upgrade_keeps_jokes_without_inventing_totals(self):
        old = self.db.path.with_name("old.sqlite3")
        with sqlite3.connect(old) as db:
            db.executescript("""
                CREATE TABLE people(id INTEGER PRIMARY KEY);
                CREATE TABLE jokes(id INTEGER PRIMARY KEY);
                CREATE TABLE deliveries(chat INTEGER, message INTEGER, joke INTEGER, meme INTEGER,
                    fingerprint TEXT, created INTEGER, PRIMARY KEY(chat, message));
            """)
            db.execute("INSERT INTO deliveries VALUES (1,2,3,NULL,'old',?)", (self.now,))
        db.close()
        store = JokeStore(old, seed=None)
        store.initialize()
        store.initialize()
        analytics = AnalyticsStore(store)
        self.assertEqual(analytics.overview(7).actions, {})
        self.assertEqual(analytics.rankings(7, "jokes")[0].label, "3")
        self.assertIn("old", StateStore(store).recall(1, 1).fingerprints)


class MediaTests(WithDatabase):
    async def test_group_photo_survives_restart_without_caption(self):
        model = AsyncMock()
        model.describe_photo.return_value = "котик"
        download = AsyncMock(return_value=b"picture")
        for file in ("file", "updated"):
            service = ChatService(model, self.db, self.state)
            about = await service.describe_photo(-1, file, "uid", "секрет", download)
            self.assertEqual(about, "котик")
        self.assertEqual(self.state.cached(-1, "photo", "uid")[:2], ("updated", "котик"))
        self.assertIsNone(self.state.cached(-2, "photo", "uid"))
        download.assert_awaited_once()
        model.describe_photo.assert_awaited_once_with(b"picture", "image/jpeg", "")
        self.now += 31 * DAY
        self.assertIsNone(self.state.cached(-1, "photo", "uid"))

    async def test_conversion_reuse_evict_and_protection(self):
        context = SimpleNamespace(bot=AsyncMock())
        msg = SimpleNamespace(chat_id=1, reply_animation=AsyncMock())
        media = SimpleNamespace(file_size=20, file_unique_id="uid", file_id="original")
        self.state.cache(1, "converted", "uid", "saved")
        handler = MediaHandlers(AsyncMock(), MediaIndex(self.state))
        handler.convert_and_reply = AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="fresh")))
        await handler.gif_from_media(msg, media, ".png", context)
        msg.reply_animation.assert_awaited_once_with("saved")
        context.bot.get_file.assert_not_awaited()
        msg.reply_animation.side_effect = BadRequest("wrong file identifier")
        await handler.gif_from_media(msg, media, ".png", context)
        self.assertEqual(self.state.cached(1, "converted", "uid")[:2], ("fresh", ""))
        media.file_unique_id = "protected"
        await handler.gif_from_media(msg, media, ".png", context, cacheable=False)
        self.assertIsNone(self.state.cached(1, "converted", "protected"))
        self.state.forget(1, 1)
        self.assertIsNone(self.state.cached(1, "converted", "uid"))


class AdminTests(WithDatabase):
    async def test_real_dispatch_reaction_and_admin_buttons(self):
        me = {"id": 42, "is_bot": True, "first_name": "Гойдик", "username": "unit_bot"}
        user = {"id": 11, "is_bot": False, "first_name": "Иван"}
        chat = {"id": 11, "type": "private"}
        sent, edited, callbacks = [], [], []

        async def telegram(self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            args = request_data.parameters if request_data else {}
            if endpoint == "getMe":
                result = me
            elif endpoint in ("setMyCommands", "sendChatAction"):
                result = True
            elif endpoint == "answerCallbackQuery":
                callbacks.append(args)
                result = True
            elif endpoint in ("sendMessage", "editMessageText"):
                result = {"message_id": 100 + len(sent), "date": 123, "chat": chat, "from": me, "text": args["text"]}
                if endpoint == "sendMessage":
                    sent.append(result)
                else:
                    edited.append(result)
            else:
                raise AssertionError(endpoint)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        async def dispatch(**payload):
            await app.process_update(Update.de_json({"update_id": 1, **payload}, app.bot))

        async def command(text, actor=11):
            await dispatch(message={"message_id": len(sent) + 1, "date": 123, "from": {**user, "id": actor},
                                    "chat": {**chat, "id": actor}, "text": text,
                                    "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]})

        async def click(data, actor=11):
            await dispatch(callback_query={"id": str(actor), "chat_instance": "chat", "from": {**user, "id": actor},
                                           "message": sent[-1], "data": data})

        env = {"GOYDIK_DB_PATH": str(self.db.path), "JOKE_ADMIN_CHAT_ID": "11", "GEMINI_API_KEY": "test-key"}
        self.state.save_animation(-1, dict(id="secret-id", uid="secret-uid", about="secret-description"))
        self.state.add_fact(-1, 1, "интерес", "личная запись")
        self.state.record(-1, 28, None, 0, "", "", action="gif", intent="laugh", uid="secret-uid")
        self.stats.save_attempts([self.sample("fast", 1)])
        with patch.object(HTTPXRequest, "do_request", telegram):
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                await command("/stats", 12)
                self.assertFalse(sent)
                await dispatch(message_reaction={"chat": {"type": "supergroup", "id": -1, "title": "friends"},
                                                "message_id": 28, "user": user, "date": 123, "old_reaction": [],
                                                "new_reaction": [{"type": "emoji", "emoji": "🔥"}]})
                await command("/stats")
                self.assertIn("Гифки — 1", sent[-1]["text"])
                self.assertIn("👍 1", sent[-1]["text"])
                await click("stats:models:7:all", 12)
                self.assertFalse(edited)
                self.assertTrue(callbacks[-1]["show_alert"])
                await click("stats:models:7:reply")
                self.assertIn("fast · успешно 1/1", edited[-1]["text"])
                self.assertIn("p95 1.00 с", edited[-1]["text"])
                await click("stats:gifs:30:all")
                self.assertIn("с описанием — 1", edited[-1]["text"])
                await command("/learning 30")
                self.assertIn("оценено 1/1", sent[-1]["text"])
                await command("/top_jokes")
                self.assertIn("Пока нет данных", sent[-1]["text"])
                await command("/models 1 invalid")
                self.assertIn("Период", sent[-1]["text"])
                for message in sent + edited:
                    self.assertNotIn("secret", message["text"])
                    self.assertNotIn("личная запись", message["text"])
            await app.post_shutdown(app)
