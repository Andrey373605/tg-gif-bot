import asyncio
import csv
import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from telegram import Update
from telegram.request import HTTPXRequest

import bot
import export_learning
from goydik.adapters.analytics import AnalyticsStore
from goydik.adapters.database import JokeStore
from goydik.adapters.state import StateStore
from goydik.adapters.training import TrainingStore
from goydik.application.consolidation import BATCH_SIZE, MIN_AGE_SECONDS, Consolidator
from goydik.application.export import export_parts
from goydik.application.ports import GoydikError, Reply
from goydik.application.chat import ChatService, Question
from goydik.domain.conversation import Conversation
from goydik.domain.feedback import reply_feedback
from goydik.domain.jokes import Identity
from goydik.domain.memory import DAY
from goydik.domain.training import Example
from goydik.handlers.reactions import ReactionTracker


class TrainingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = JokeStore(Path(tmp.name) / "base.sqlite3", seed=None)
        self.db.initialize()
        self.now = int(time.time())
        self.store = StateStore(self.db, lambda: self.now)
        self.archive = TrainingStore(self.db, lambda: self.now)

    def send(self, message, chat=-1, author=12, prompt="шутка", answer="ответ"):
        self.store.record(chat, message, None, 0, "", "", intent="banter", tone="поддержи разговор",
                          example=Example(author, prompt, answer))

    async def test_reaction_during_send_waits_until_delivery_is_recorded(self):
        chat = -1001234567890
        tracker = ReactionTracker()
        reports = AnalyticsStore(self.db, lambda: self.now)
        update = Update.de_json({"update_id": 45, "message_reaction": {
            "chat": {"id": chat, "type": "supergroup"}, "message_id": 72, "date": self.now,
            "user": {"id": 8, "first_name": "Иван", "is_bot": False},
            "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "😈"}]}}, None)
        with tracker.delivery():
            reaction = asyncio.create_task(tracker.record(self.store, update))
            await asyncio.sleep(0)
            self.assertEqual(tracker.received, 1)
            self.assertFalse(reaction.done())
            self.send(72, chat=chat)
        await asyncio.wait_for(reaction, timeout=3)
        self.assertEqual((tracker.matched, tracker.errors), (1, 0))
        row, = self.archive.rows(rated=True)
        self.assertEqual((row["reactions"][0]["emojis"], row["score"]), (["😈"], 1))
        self.assertEqual(reports.overview(1).positive, 1)
        self.assertEqual(reports.reaction_stats(chat), (1, 1, 1, 1))
        self.assertEqual(reports.reaction_stats(-2), (0, 0, 0, 0))
        self.assertTrue(self.store.reaction_counts(chat, 72, [], self.now, 90))
        self.assertEqual(reports.reaction_stats(chat).rated_pending, 0)
        self.assertTrue(self.archive.finish_batch(chat, [1], []))
        self.assertEqual(reports.reaction_stats(chat), (1, 1, 0, 0))

    async def test_failed_delivery_does_not_block_reactions(self):
        tracker = ReactionTracker()
        with self.assertRaises(RuntimeError), tracker.delivery():
            raise RuntimeError("send failed")
        self.assertFalse(tracker.pending)

    def test_database_logs_commit_skip_counts_autocommit_and_rollback_without_content(self):
        private = "private-example-do-not-log"
        with self.assertLogs("goydik.adapters", level="INFO") as logs:
            self.send(52, prompt=private)
            self.send(52, prompt=private)
            self.store.save_animation(-1, dict(id=private, uid=private, about=private))
            self.db.log_counts()
            with self.assertRaises(RuntimeError), self.db.connection(write=True) as db:
                db.execute("DELETE FROM learning_examples")
                raise RuntimeError(private)
        output = "\n".join(logs.output)
        self.assertNotIn(private, output)
        self.assertIn("deliveries.INSERT=1 learning_examples.INSERT=1", output)
        self.assertIn("deliveries.INSERT=0", output)
        self.assertIn("reason=duplicate", output)
        self.assertIn("animations.UPSERT=1", output)
        self.assertIn("learning_examples=1", output)
        self.assertIn("unconfirmed", output)
        self.assertNotIn("learning_examples.DELETE=1", output)
        self.assertEqual(len(list(self.archive.rows())), 1)
        with self.assertLogs("goydik.adapters", level="INFO") as invalid:
            with self.assertRaises(ValueError):
                self.store.style(-1, 1, "подколы", "999")
        self.assertIn("validation_before_write", invalid.output[0])
        self.assertNotIn("unconfirmed", str(invalid.output))

    def test_short_replies_and_ambiguous_feedback(self):
        for text in ("хахахаха", "АХАХ!", "ахах ахах", "😂🤣", "ору", "разъебал", "Хорош!",
                     "гениально", "жиза", "в точку"):
            self.assertEqual(reply_feedback(text).score, 1, text)
        for text in ("не смешно", "кринж", "задолбал", "повторяешься"):
            self.assertEqual(reply_feedback(text).score, -1, text)
        for text in ("а дальше", "ну да, гениально 🙄", "«хорош»", "гениально...", "не кринж",
                     "гениально /s", "смешно?", "ахах, это не смешно", "не повторяешься", ""):
            self.assertIsNone(reply_feedback(text), text)

    def test_text_vote_merges_with_emoji_in_both_orders_and_survives_restart(self):
        self.send(10)
        def reply(text, message=11, seq=1):
            return self.store.record_reply_feedback(-1, 10, 5, message, reply_feedback(text), self.now, seq)

        self.assertTrue(reply("ахах"))
        self.assertTrue(reply("ахах"))
        self.assertFalse(self.store.record_reply_feedback(-2, 10, 5, 11, reply_feedback("хорош"), self.now, 1))
        self.assertEqual(self.archive.pending_batch(1, 0)[2][0]["reply_feedback"], ["laugh"])
        self.assertEqual(self.store.recall(-1, 5).feedback.formats[("banter", "reply")].balance, 1)
        self.store.vote(-1, 10, 5, 1, emojis=["😈"], seq=1)
        self.db.initialize()
        self.assertTrue(reply("не смешно", 12))
        row, = self.archive.rows(rated=True)
        self.assertEqual((row["score"], row["positive"], row["negative"]), (1, 1, 0))
        signal, = row["reactions"]
        self.assertEqual((signal["source"], signal["reply_kind"], signal["reply_score"]),
                         ("reaction", "dislike", -1))
        self.assertNotIn("reply_feedback", self.archive.pending_batch(1, 0)[2][0])
        self.assertFalse(reply("хорош", 11, 3))
        self.store.vote(-1, 10, 5, 0, emojis=[], seq=2)
        row, = self.archive.rows(rated=True)
        self.assertEqual((row["score"], row["reactions"][0]["source"]), (-1, "reply"))
        self.assertEqual(AnalyticsStore(self.db).overview(1).negative, 1)
        self.assertTrue(reply("хорош", 12, 4))
        self.assertTrue(reply("а дальше?", 12, 5))
        self.assertFalse(reply("ахах", 12, 4))
        self.assertFalse(list(self.archive.rows(rated=True)))
        self.assertEqual(AnalyticsStore(self.db).overview(1).rated, 0)
        self.store.vote(-1, 10, 5, -1, emojis=["👎"], seq=3)
        self.assertTrue(reply("жиза", 13))
        self.assertEqual(self.archive.pending_batch(1, 0)[2][0]["score"], -1)
        self.store.vote(-1, 10, 5, 0, emojis=["🤔"], seq=4)
        self.assertEqual(self.archive.pending_batch(1, 0)[2][0]["score"], 1)
        self.store.forget(-1, 5)
        self.assertFalse(list(self.archive.rows(rated=True)))
        self.assertEqual(AnalyticsStore(self.db).overview(1).rated, 0)
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reply_feedback").fetchone()[0], 0)

    def test_reply_retention_and_anonymous_totals(self):
        for mid in (10, 20):
            self.send(mid)
            self.store.record_reply_feedback(-1, mid, 5, mid + 1, reply_feedback("ору"), self.now, 1)
        counts = [{"emojis": ["👍"], "count": 2, "score": 1, "anonymous": True, "changed": self.now}]
        self.store.reaction_counts(-1, 20, counts, self.now, 2)
        self.assertEqual([r["score"] for r in self.archive.rows()], [1, 2])
        self.store.reaction_counts(-1, 20, [], self.now, 3)
        self.assertTrue(self.archive.finish_batch(-1, [1], []))
        self.assertEqual(AnalyticsStore(self.db).overview(1).positive, 2)
        self.now += 31 * DAY
        self.send(30)
        self.assertEqual([row["score"] for row in self.archive.rows(rated=True)], [1, 1])
        self.assertTrue(self.archive.finish_batch(-1, [2], []))
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reply_feedback").fetchone()[0], 2)
        self.store.forget(-1, 5)
        self.assertFalse(list(self.archive.rows(rated=True)))

    async def test_learning_keeps_pending_on_failure_then_archives_only_the_processed_rows(self):
        for i in range(1, BATCH_SIZE):
            self.send(i, prompt="снова чайник", answer="это новичок")
        self.send(1, chat=-2)
        self.store.vote(-1, 1, 15, 1, emojis=["👍"])
        model = AsyncMock()
        worker = Consolidator(self.archive, model)
        self.assertFalse(await worker.once())
        model.consolidate.assert_not_awaited()
        self.send(BATCH_SIZE)
        model.consolidate.side_effect = GoydikError("quota")
        with self.assertRaises(GoydikError):
            await worker.once()
        self.assertEqual(len(list(self.archive.rows(chat=-1))), BATCH_SIZE)
        model.consolidate.side_effect = None
        model.consolidate.return_value = [{"kind": "humor", "keywords": "чайник", "note": "Новичков называют чайниками."}]
        self.assertTrue(await worker.once())
        self.assertEqual(model.consolidate.await_args.args[0][0]["score"], 1)
        self.assertEqual(len(list(self.archive.rows(chat=-1))), BATCH_SIZE)
        self.assertTrue(all(row["batch_id"] for row in self.archive.rows(chat=-1)))
        self.assertIsNone(self.archive.pending_batch(BATCH_SIZE, MIN_AGE_SECONDS))
        self.assertEqual(len(list(self.archive.rows(chat=-2))), 1)
        self.assertEqual(self.store.recall(-1, 12).learned, model.consolidate.return_value)
        self.assertFalse(self.store.recall(-2, 12).learned)
        model.ask.return_value = Reply("пример")
        service = ChatService(model, self.db, self.store)
        question = Question(-1, 200, True, "Участник", "опять чайник", None, "опять чайник",
                            [], None, Identity("Участник", telegram_id=12))
        await service.answer(Conversation(), question)
        self.assertEqual(model.ask.await_args.kwargs["plan"].learned, ["Новичков называют чайниками."])
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM learning_reactions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT source_count FROM learned_notes").fetchone()[0], BATCH_SIZE)

    def test_learning_does_not_restore_erased_source_rows(self):
        self.send(1, author=12)
        self.send(2, author=13)
        chat, ids, _ = self.archive.pending_batch(2, 0)
        self.store.forget(chat, 12)
        self.assertFalse(self.archive.finish_batch(chat, ids, [{"note": "старые данные"}]))
        self.assertEqual(len(list(self.archive.rows())), 1)
        self.assertEqual(self.store.recall(chat, 0).learned, [])

    def test_exact_reactions_replace_remove_and_survive_stats_expiry(self):
        self.send(1)
        self.send(1)
        self.send(1, chat=-2)
        for _ in range(2):
            self.store.vote(-1, 1, 15, 1, emojis=["🔥", "👍"], seq=1)
        self.store.vote(-1, 1, 16, 0, emojis=["🤔"])
        row, = self.archive.rows(rated=True)
        self.assertEqual((row["positive"], row["negative"], row["neutral"], row["score"]), (1, 0, 1, 1))
        self.assertEqual(sorted(len(r["emojis"]) for r in row["reactions"]), [1, 2])
        self.store.vote(-1, 1, 15, 1, emojis=["🤣"], seq=2)
        self.store.vote(-1, 1, 15, -1, emojis=["👎"], seq=1)
        self.assertIn("🤣", str(list(self.archive.rows())))
        self.now += 35 * DAY
        self.send(2)
        self.assertFalse(list(self.archive.rows(30, rated=True)))
        self.store.vote(-1, 1, 15, -1, emojis=["👎"])
        self.db.initialize()
        row, = self.archive.rows(rated=True)
        self.assertEqual(row["negative"], 1)
        self.store.vote(-1, 1, 15, 0, emojis=[], seq=3)
        self.store.vote(-1, 1, 15, 1, emojis=["👍"], seq=2)
        self.store.forget(-1, 16)
        self.assertFalse(list(self.archive.rows(rated=True)))
        self.store.forget(-1, 12)
        self.assertEqual(len(list(self.archive.rows())), 1)
        self.assertEqual(len(list(self.archive.rows(chat=-2))), 1)

    def test_anonymous_counts_are_exported_without_double_counting(self):
        self.send(1)
        self.store.vote(-1, 1, 15, 1, emojis=["👍"])
        counts = [{"emojis": ["👍"], "count": 3, "score": 1, "anonymous": True, "changed": self.now},
                  {"emojis": ["👎"], "count": 2, "score": -1, "anonymous": True, "changed": self.now}]
        self.assertTrue(self.store.reaction_counts(-1, 1, counts, self.now, 2))
        self.assertFalse(self.store.reaction_counts(-1, 1, [], self.now, 1))
        self.assertFalse(self.store.reaction_counts(-1, 5, counts, self.now, 2))
        self.db.initialize()
        row, = self.archive.rows(rated=True)
        self.assertEqual((row["positive"], row["negative"], row["score"]), (3, 2, 1))
        self.store.reaction_counts(-1, 1, [], self.now, 3)
        self.assertFalse(list(self.archive.rows(rated=True)))

    def test_csv_jsonl_scoping_chunking_and_no_raw_ids(self):
        for i in range(1, 72):
            self.send(i, prompt='=SUM(2;3)\n"я"', answer="ответ\nещё")
        csv_parts = list(export_parts(self.archive, max_bytes=1024))
        self.assertGreater(len(csv_parts), 1)
        ids = []
        for content, count in csv_parts:
            rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig")), delimiter=";"))
            self.assertEqual(len(rows), count)
            self.assertTrue(rows[0]["prompt"].startswith("'="))
            ids.extend(int(row["id"]) for row in rows)
        self.assertEqual(ids, list(range(1, 72)))
        doc, = export_parts(self.archive, "jsonl")
        row = json.loads(doc[0].splitlines()[0])
        self.assertEqual(row["prompt"], '=SUM(2;3)\n"я"')
        self.assertFalse({"author", "chat", "message", "actor"} & row.keys())
        self.assertFalse(list(export_parts(self.archive, "csv", chat=-99)))

    def test_cli_and_libsql_driver_substitute(self):
        driver = Mock()
        driver.connect.side_effect = lambda **kwargs: sqlite3.connect(self.db.path, isolation_level=None)
        env = {"TURSO_DATABASE_URL": "libsql://test", "TURSO_AUTH_TOKEN": "mock"}
        output = self.db.path.parent / "out.jsonl"
        with patch.dict("sys.modules", libsql=driver), patch.object(export_learning, "read_env", return_value=env):
            remote = export_learning.store_from_env(env)
            remote.initialize()
            self.store = StateStore(remote)
            self.send(7)
            self.store.vote(-1, 7, 8, 1, emojis=["🔥"])
            with patch("sys.argv", ["export_learning.py", "--rated", "--format", "jsonl", "--output", str(output)]):
                export_learning.main()
            self.assertEqual(json.loads(output.read_text("utf8"))["reactions"][0]["emojis"], ["🔥"])
            driver.connect.assert_called_with(database="libsql://test", auth_token="mock", isolation_level=None)

    async def test_admin_group_changes_stay_in_scope_until_confirmation(self):
        from types import SimpleNamespace as NS
        from goydik.handlers.memory import MemoryHandlers
        from goydik.handlers.joke_admin import JokeAdmin
        admin = JokeAdmin(self.db, "11")
        memory = MemoryHandlers(self.store)
        user = NS(id=11, is_bot=False)
        chat = NS(id=11, type="private")
        msg = NS(chat_id=11, chat=chat, from_user=user, sender_chat=None, reply_to_message=None, reply_text=AsyncMock())
        update = NS(effective_chat=chat, effective_user=user, message=msg, callback_query=None)
        context = NS(user_data={})
        for command in ("/scope -2", "/lore add чайник | новичок | игра | работа", "/scope -3"):
            msg.text = command
            context.args = command.split()[1:]
            await admin.protect(memory.command)(update, context)
        token = next(iter(memory.drafts))
        query = NS(message=msg, from_user=user, data=f"mem:{token}:yes", answer=AsyncMock(), edit_message_text=AsyncMock())
        update.callback_query = query
        update.effective_chat = NS(id=-2, type="supergroup")
        await admin.protect(memory.callback)(update, context)
        self.assertFalse(self.store.memes(-2))
        update.effective_chat = chat
        await admin.protect(memory.callback)(update, context)
        self.assertEqual(self.store.memes(-2)[0].name, "чайник")
        self.assertFalse(self.store.memes(-3))

    async def test_admin_only_dm_settings_and_export_roundtrip(self):
        me = {"id": 42, "is_bot": True, "first_name": "Гойдик", "username": "unit_bot"}
        chats = {i: {"id": i, "type": "private" if i > 0 else "supergroup"} for i in [11, 12, -1001234567890]}
        commands, sent, files, callbacks = [], [], [], []
        member_status = "member"

        async def telegram(request, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            args = request_data.parameters if request_data else {}
            if endpoint == "getMe":
                result = me
            elif endpoint == "getChatMember":
                self.assertEqual(int(args["chat_id"]), -1001234567890)
                result = {"status": member_status, "user": me, "is_anonymous": False}
            elif endpoint == "getWebhookInfo":
                result = {"url": "https://example.invalid/hidden", "has_custom_certificate": False,
                          "pending_update_count": 0, "allowed_updates": ["message_reaction", "message_reaction_count"]}
            elif endpoint == "setMyCommands":
                commands.extend(c["command"] for c in args["commands"])
                result = True
            elif endpoint in ("answerCallbackQuery", "sendChatAction"):
                if endpoint == "answerCallbackQuery":
                    callbacks.append(args)
                result = True
            elif endpoint in ("sendMessage", "sendDocument"):
                result = {"message_id": 100 + len(sent), "date": 123, "from": me, "chat": chats[args["chat_id"]],
                          "text": args.get("text", "")}
                if endpoint == "sendDocument":
                    file = next(iter(request_data.multipart_data.values()))
                    files.append((args["chat_id"], file[0], file[1]))
                sent.append(result)
            else:
                raise AssertionError(endpoint)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        def user(uid):
            return {"id": uid, "is_bot": False, "first_name": "Иван"}

        async def dispatch(**payload):
            await app.process_update(Update.de_json({"update_id": 8, **payload}, app.bot))

        async def message(text, chat=11, uid=11, **extra):
            kind = "bot_command" if text.startswith("/") else "mention"
            entities = [{"type": kind, "offset": 0, "length": len(text.split()[0])}] if text[0] in "/@" else []
            await dispatch(message={"message_id": 22, "date": 123, "chat": chats[chat], "from": user(uid),
                                    "text": text, "entities": entities, **extra})

        env = {"GOYDIK_DB_PATH": str(self.db.path), "ADMIN_USER_ID": "11", "ADMIN_CHAT_ID": "-1001234567890"}
        model = AsyncMock()
        model.ask.return_value = Reply("вот это поворот", memory_candidate={"kind": "интерес", "body": "что-то"})
        with patch.object(HTTPXRequest, "do_request", telegram), patch.object(bot, "model_from_env", return_value=model):
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                self.assertFalse({"style", "scope", "remember", "memory", "lore", "gif_save", "export_learning"} & set(commands))
                for chat, uid in ((-1001234567890, 11), (-1001234567890, 12), (12, 12)):
                    for text in ("/style подколы 9", "/remember привет", "/scope -1001234567890", "/gif_save", "/stats",
                                 "/learning", "/reaction_status", "/joke_add общий | текст", "/export_learning"):
                        await message(text, chat, uid)
                    self.assertFalse(sent or files)
                    await message("/help", chat, uid)
                    self.assertNotIn("/style", sent.pop()["text"])
                await message("/help")
                self.assertIn("/style", sent[-1]["text"])
                await message("/style подколы 10/10")
                self.assertIn("Личные настройки", sent[-1]["text"])
                self.assertIn("Подколы — 10/10", sent[-1]["text"])
                self.assertEqual(self.store.recall(11, 11).style.tease, 10)
                await message("/scope -1001234567890")
                await message("/reaction_status")
                self.assertIn("Telegram не присылает реакции", sent[-1]["text"])
                member_status = "creator"
                await message("/reaction_status")
                self.assertIn("Бот — администратор", sent[-1]["text"])
                self.assertIn("включены", sent[-1]["text"])
                self.assertNotIn("hidden", sent[-1]["text"])
                for value in ("0", "0/10", "7 / 10", "10", "10/10"):
                    await message("/style подколы " + value)
                    self.assertIn("Группа -1001234567890", sent[-1]["text"])
                    self.assertEqual(self.store.recall(-1001234567890, 12).style.tease, int(value.split("/")[0]))
                for invalid in ("11/10", "7/5", "-1", "3.5", "10/10/10", ""):
                    await message("/style подколы " + invalid)
                    self.assertIn("от 0 до 10", sent[-1]["text"])
                await message("/style")
                self.assertIn("Подколы — 10/10", sent[-1]["text"])
                await message("/style подколы 0")
                self.assertEqual(self.store.recall(-1001234567890, 12).style.tease, 0)
                self.assertEqual(self.store.recall(11, 11).style.tease, 10)
                await message("@unit_bot привет", -1001234567890, 12)
                group_answer = sent[-1]
                model.ask.return_value = None
                await message("хахахаха", -1001234567890, 11)
                await message("хахахаха", -1001234567890, 11, reply_to_message={**group_answer, "from": user(12)})
                await message("хахахаха", -1001234567890, 11, reply_to_message=group_answer, has_protected_content=True)
                self.assertFalse(list(self.archive.rows(rated=True)))
                await message("хахахаха", -1001234567890, 11, reply_to_message=group_answer)
                row, = self.archive.rows(rated=True)
                self.assertEqual((row["answer"], row["score"], row["reactions"][0]["reply_kind"]),
                                 ("вот это поворот", 1, "laugh"))
                self.assertEqual(sent[-1], group_answer)
                await dispatch(edited_message={"chat": chats[-1001234567890], "message_id": 22, "date": 123,
                                               "edit_date": 126, "from": user(11), "text": "кринж",
                                               "reply_to_message": group_answer})
                self.assertEqual(next(self.archive.rows())["score"], -1)
                model.ask.return_value = Reply("вот это поворот")
                await dispatch(message_reaction={"chat": chats[-1001234567890], "message_id": group_answer["message_id"],
                                                "user": user(11), "date": 123, "old_reaction": [],
                                                "new_reaction": [{"type": "emoji", "emoji": "🔥"}]})
                await message("приватная реплика", 12, 12)
                await message("@unit_bot защита", -1001234567890, 12, has_protected_content=True)
                await message("@unit_bot мой пароль", -1001234567890, 12)
                await message("/export_learning jsonl all rated")
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0][0], 11)
                row = json.loads(files[0][2])
                self.assertEqual((row["prompt"], row["answer"], row["score"]), ("привет", "вот это поворот", 1))
                self.assertEqual(row["reactions"][0]["emojis"], ["🔥"])
                self.assertEqual(len(list(self.archive.rows())), 1)
                await dispatch(message_reaction_count={"chat": chats[-1001234567890], "message_id": group_answer["message_id"],
                                                       "date": 124, "reactions": [
                                                           {"type": {"type": "emoji", "emoji": "🔥"}, "total_count": 3}]})
                archived, = self.archive.rows(rated=True)
                self.assertEqual(archived["positive"], 3)
                self.assertTrue(archived["reactions"][0]["anonymous"])
                await message("/reaction_status")
                self.assertIn("Совпало с ответами бота — 2", sent[-1]["text"])
                self.assertIn("голосов за и против — 1", sent[-1]["text"])
                self.assertIn("с оценками или реакциями — 1 из 1", sent[-1]["text"])
                for uid, chat in ((12, 12), (11, -1001234567890), (11, 11)):
                    await dispatch(callback_query={"id": str(uid), "chat_instance": "chat", "from": user(uid),
                                                   "message": {**sent[-1], "chat": chats[chat]}, "data": "export:csv:7"})
                self.assertEqual(len(files), 2)
                self.assertEqual(files[1][0], 11)
                self.assertTrue(files[1][1].endswith(".csv"))
            await app.post_shutdown(app)
