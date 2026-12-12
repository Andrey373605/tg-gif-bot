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
from goydik.adapters.database import JokeStore
from goydik.adapters.state import StateStore
from goydik.adapters.training import TrainingStore
from goydik.application.export import export_parts
from goydik.application.ports import Reply
from goydik.domain.memory import DAY
from goydik.domain.training import Example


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
        chats = {i: {"id": i, "type": "private" if i > 0 else "supergroup"} for i in [11, 12, -1]}
        commands, sent, files, callbacks = [], [], [], []

        async def telegram(self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            args = request_data.parameters if request_data else {}
            if endpoint == "getMe":
                result = me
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

        env = {"GOYDIK_DB_PATH": str(self.db.path), "ADMIN_USER_ID": "11", "ADMIN_CHAT_ID": "-1"}
        model = AsyncMock()
        model.ask.return_value = Reply("вот это поворот", memory_candidate={"kind": "интерес", "body": "что-то"})
        with patch.object(HTTPXRequest, "do_request", telegram), patch.object(bot, "model_from_env", return_value=model):
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                self.assertFalse({"style", "scope", "remember", "memory", "lore", "gif_save", "export_learning"} & set(commands))
                for chat, uid in ((-1, 11), (-1, 12), (12, 12)):
                    for text in ("/style подколы 9", "/remember привет", "/scope -1", "/gif_save", "/stats",
                                 "/learning", "/joke_add общий | текст", "/export_learning"):
                        await message(text, chat, uid)
                    self.assertFalse(sent or files)
                    await message("/help", chat, uid)
                    self.assertNotIn("/style", sent.pop()["text"])
                await message("/help")
                self.assertIn("/style", sent[-1]["text"])
                await message("/scope -1")
                await message("/style подколы 0")
                self.assertEqual(self.store.recall(-1, 12).style.tease, 0)
                await message("@unit_bot привет", -1, 12)
                group_answer = sent[-1]
                await dispatch(message_reaction={"chat": chats[-1], "message_id": group_answer["message_id"],
                                                "user": user(11), "date": 123, "old_reaction": [],
                                                "new_reaction": [{"type": "emoji", "emoji": "🔥"}]})
                await message("приватная реплика", 12, 12)
                await message("@unit_bot защита", -1, 12, has_protected_content=True)
                await message("@unit_bot мой пароль", -1, 12)
                await message("/export_learning jsonl all rated")
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0][0], 11)
                row = json.loads(files[0][2])
                self.assertEqual((row["prompt"], row["answer"], row["score"]), ("привет", "вот это поворот", 1))
                self.assertEqual(row["reactions"][0]["emojis"], ["🔥"])
                self.assertEqual(len(list(self.archive.rows())), 1)
                for uid, chat in ((12, 12), (11, -1), (11, 11)):
                    await dispatch(callback_query={"id": str(uid), "chat_instance": "chat", "from": user(uid),
                                                   "message": {**sent[-1], "chat": chats[chat]}, "data": "export:csv:7"})
                self.assertEqual(len(files), 2)
                self.assertEqual(files[1][0], 11)
                self.assertTrue(files[1][1].endswith(".csv"))
            await app.post_shutdown(app)
