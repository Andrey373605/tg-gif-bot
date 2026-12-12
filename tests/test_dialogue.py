import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from goydik.adapters.database import JokeStore
from goydik.adapters.gemini import answer_parser, TryNext
from goydik.adapters.prompts import Prompts
from goydik.adapters.state import StateStore
from goydik.application.chat import ChatService, Question
from goydik.application.library import GifLibrary
from goydik.application.ports import GoydikError, Reply, StorageError
from goydik.domain.conversation import Conversation
from goydik.domain.dialogue import ReplyPlan, intent_for
from goydik.domain.gifs import IN_PROMPT, PER_CHAT
from goydik.domain.jokes import Identity
from goydik.domain.memory import DAY


class DialogueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = JokeStore(Path(tmp.name) / "test.sqlite3", seed=None)
        self.db.initialize()
        self.now = int(time.time())
        self.state = StateStore(self.db, lambda: self.now)
        self.model = AsyncMock()
        self.model.ask.return_value = Reply("конечно")
        self.memory = Conversation()
        self.sender = Identity("Олег", "first_user", 1)
        self.service = ChatService(self.model, self.db, self.state, GifLibrary(self.state))

    async def ask(self, text, topic=None, replied=None):
        q = Question(-1, 100, True, "Олег", text, None, text, [], replied, self.sender, topic=topic)
        return await self.service.answer(self.memory, q)

    def test_existing_database_upgrade_via_libsql_adapter(self):
        path = self.db.path.with_name("old.sqlite3")
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT, username TEXT);
                CREATE TABLE jokes(id INTEGER PRIMARY KEY, person_id INTEGER, body TEXT, priority INTEGER);
                INSERT INTO jokes VALUES(36, NULL, 'прежний прикол', 4);
            """)
        db.close()
        libsql = Mock()
        libsql.connect.side_effect = lambda **kwargs: sqlite3.connect(path, isolation_level=None)
        with patch.dict("sys.modules", libsql=libsql):
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="test")
            remote.initialize()
            state = StateStore(remote)
            state.add_fact(-1, 1, "интерес", "музыка")
            state.save_animation(-1, dict(id="file", uid="unique", about="шок"))
            remote.initialize()
            self.assertEqual(remote.get(36)["body"], "прежний прикол")
            self.assertEqual(state.recall(-1, 1).facts[0].body, "музыка")
            self.assertEqual(state.animations(-1)[0]["about"], "шок")
            libsql.connect.assert_called_with(database="libsql://mock", auth_token="test", isolation_level=None)

    def test_remote_transaction_uses_driver_commit(self):
        class Remote:
            def __init__(self, path):
                self.connection = sqlite3.connect(path, isolation_level=None)

            def execute(self, sql, params):
                if sql in {"COMMIT", "ROLLBACK"}:
                    raise ValueError("transaction control must use driver methods")
                return self.connection.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        libsql = Mock()
        libsql.connect.side_effect = lambda **kwargs: Remote(self.db.path)
        with patch.dict("sys.modules", libsql=libsql):
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="test")
            state = StateStore(remote)
            state.save_animation(-1, dict(id="file", uid="unique", about="кот смеётся"))
            with self.assertRaises(RuntimeError):
                with remote.connection(write=True) as db:
                    db.execute("DELETE FROM animations")
                    raise RuntimeError("abort")
            self.assertEqual(state.animations(-1)[0]["about"], "кот смеётся")

    async def test_animation_writes_do_not_require_remote_commit(self):
        statements = []

        class Remote(sqlite3.Connection):
            def execute(self, sql, params=()):
                statements.append(sql.strip().split()[0])
                return super().execute(sql, params)

            def commit(self):
                raise ValueError("transaction timed out")

        driver = Mock()
        driver.connect.side_effect = lambda **kwargs: Remote(self.db.path, isolation_level=None)
        with patch.dict("sys.modules", libsql=driver):
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="test")
            state = StateStore(remote)
            state.save_animation(-1, dict(id="first", uid="a", about=""))
            lib = GifLibrary(state)
            self.model.describe_gif.return_value = "котик"
            await lib.describe(self.model, -1, "first", "a", 0, "video/mp4", "",
                               AsyncMock(return_value=b"data"), existing=True)
            self.assertEqual(statements, ["INSERT", "SELECT", "UPDATE"])
            self.assertEqual(StateStore(remote).animations(-1)[0]["about"], "котик")
            self.assertFalse(state.undescribed_animations())
            with self.assertRaises(StorageError) as failure:
                with remote.connection(write=True):
                    pass
            self.assertIn("timeout", str(failure.exception.__cause__))

    async def test_retry_after_lost_response_preserves_remote_edits(self):
        lib = self.service.library
        await lib.save(-1, "first", "a", 10, "video/mp4")
        download = AsyncMock(return_value=b"gif")
        self.model.describe_gif.return_value = "из модели"
        fill = self.state.fill_animation
        attempts = []

        def lost_response(chat, uid, about):
            attempts.append(about)
            result = fill(chat, uid, about)
            if len(attempts) == 1:
                self.state.save_animation(chat, dict(id="fresh", uid=uid, about="вручную"))
                raise StorageError("lost response")
            return result

        with patch.object(self.state, "fill_animation", side_effect=lost_response), \
                patch("goydik.application.library.WRITE_RETRY_DELAYS", (0, 0, 0)):
            result = await lib.describe(self.model, -1, "first", "a", 10, "video/mp4", "", download)
        self.assertEqual(attempts, ["из модели", "из модели"])
        self.assertEqual(result, "вручную")
        self.assertEqual(lib.gifs.find(-1, "a")["id"], "fresh")
        self.assertEqual(self.state.animations(-1)[0]["about"], "вручную")
        self.model.describe_gif.assert_awaited_once()
        download.assert_awaited_once()

    async def test_failed_writes_reuse_generated_description_until_stored(self):
        lib = self.service.library
        await lib.save(-1, "first", "a", 10, "video/mp4")
        download = AsyncMock(return_value=b"gif")
        self.model.describe_gif.return_value = "котик"

        async def describe():
            return await lib.describe(self.model, -1, "first", "a", 10, "video/mp4", "", download, existing=True)

        with patch.object(self.state, "fill_animation", side_effect=StorageError("outage")) as save, \
                patch("goydik.application.library.WRITE_RETRY_DELAYS", (0, 0, 0)), \
                self.assertLogs("goydik.application.library", "WARNING"):
            self.assertEqual(await describe(), "котик")
            self.assertEqual(save.call_count, 3)
        self.assertEqual(self.state.animations(-1)[0]["about"], "")
        self.assertEqual(await describe(), "котик")
        self.assertFalse(lib.pending)
        self.assertEqual(self.state.animations(-1)[0]["about"], "котик")
        self.model.describe_gif.assert_awaited_once()
        download.assert_awaited_once()

    def test_animation_limit_is_atomic_and_scoped_even_on_timestamp_ties(self):
        self.state.save_animation(-2, dict(id="file", uid="0", about="other"))
        for i in range(PER_CHAT + 1):
            self.state.save_animation(-1, dict(id="file", uid=str(i), about=""))
        self.assertIsNone(self.state.fill_animation(-1, "0", "removed"))
        self.assertEqual(len(self.state.undescribed_animations(limit=PER_CHAT + 5)), PER_CHAT)
        self.assertEqual(self.state.animations(-1)[-1]["uid"], str(PER_CHAT))
        self.assertEqual(self.state.animations(-2)[0]["about"], "other")

    async def test_simultaneous_descriptions_and_manual_edits(self):
        library = self.service.library
        download = AsyncMock(return_value=b"gif")
        self.model.describe_gif.return_value = "котик"

        async def describe(uid):
            return await library.describe(self.model, -1, "file", uid, 20, "video/mp4", "", download)

        self.assertEqual(await asyncio.gather(describe("a"), describe("a")), ["котик", "котик"])
        self.model.describe_gif.assert_awaited_once()
        download.assert_awaited_once()

        async def edited(*args):
            await library.save(-1, "new", "b", 20, "video/mp4", "ручное описание")
            return "автоматическое"
        self.model.describe_gif.side_effect = edited
        self.assertEqual(await describe("b"), "ручное описание")
        saved = {g["uid"]: g for g in self.state.animations(-1)}
        self.assertEqual((saved["b"]["id"], saved["b"]["about"]), ("new", "ручное описание"))

    def test_done_keeps_unrelated_facts(self):
        item = self.state.add_fact(-1, 1, "интерес", "музыка")
        promise = self.state.add_fact(-1, 1, "обещание", "закончить лабу")
        self.assertFalse(self.state.forget(-1, 1, item, promise=True))
        self.assertTrue(self.state.forget(-1, 1, promise, promise=True))
        self.assertEqual(self.state.facts(-1, 1)[0].id, item)

    def test_expiry_duplicate_and_isolation(self):
        for kind in ("состояние", "событие", "обещание", "интерес"):
            self.state.add_fact(-1, 1, kind, "завтра собеседование")
        self.state.add_fact(-1, 1, "интерес", "завтра собеседование")
        self.state.style(-1, 1, "имя", "Олежка")
        self.db.initialize()
        self.assertEqual(len(self.state.recall(-1, 1).facts), 4)
        self.assertEqual(self.state.recall(-1, 1).style.name, "Олежка")
        self.assertFalse(self.state.recall(-2, 1).facts)
        self.assertFalse(self.state.recall(-1, 2).facts)
        self.now += 6 * 3600
        self.assertEqual(len(self.state.facts(-1, 1)), 3)
        self.now += 14 * DAY
        self.assertEqual(len(self.state.facts(-1, 1)), 2)
        self.now += 16 * DAY
        fact, = self.state.recall(-1, 1).facts
        self.assertEqual(fact.kind, "интерес")
        self.assertFalse(self.state.forget(-1, 2, fact.id))
        self.assertTrue(self.state.forget(-1, 1, fact.id))

    def test_votes_and_cooldown(self):
        joke = self.db.add(self.sender, "опять курсовая")
        meme = self.state.add_meme(-1, "курсовая", "легенда", "универ", "защита")
        self.assertIn(meme, self.state.recall(-1, 1).vocabulary("курсовая", self.now))
        for _ in range(2):
            self.state.record(-1, 22, joke, meme, "hash", "учёба")
            self.state.vote(-1, 22, 99, 1)
        self.assertNotIn(joke, self.db.context_details("курсовая", sender=self.sender, chat_id=-1).joke_ids)
        self.assertIn(joke, self.db.context_details("курсовая", sender=self.sender, chat_id=-2).joke_ids)
        self.assertFalse(self.state.recall(-1, 1).vocabulary("курсовая", self.now))
        self.assertEqual(self.state.memes(-1)[0].popularity, 2)
        self.state.vote(-1, 22, 99, -1)
        with self.db.connection() as db:
            stats = db.execute("SELECT usage_count,positive_reactions,negative_reactions,tags FROM joke_stats").fetchone()
        self.assertEqual(stats, (1, 0, 1, "учёба"))
        self.assertEqual(self.state.memes(-1)[0].popularity, 0)
        self.state.vote(-1, 22, 99, 0)
        self.assertEqual(self.state.memes(-1)[0].popularity, 1)

    async def test_reply_address_and_relevant_facts(self):
        self.state.add_fact(-1, 1, "интерес", "плавание")
        self.state.add_fact(-1, 2, "интерес", "люблю футбол")
        self.state.add_fact(-1, 2, "факт", "кошка")
        self.state.style(-1, 2, "подколы", "0")
        await self.ask("футбол", replied=Identity("Саша", telegram_id=2))
        args = self.model.ask.await_args.kwargs
        self.assertEqual(args["plan"].target_id, 2)
        line, = args["plan"].memories
        self.assertIn("футбол", line)
        self.assertFalse(args["joke_context"])

    async def test_repeat_after_restart(self):
        self.model.ask.return_value = Reply("ага", idea="пельмени на парах")
        reply = await self.ask("доброе утро")
        await self.service.delivered(self.memory, -1, None, 4, reply)
        self.memory = Conversation()
        self.db.initialize()
        self.model.ask.side_effect = [Reply("точно", idea="на парах пельмени"), Reply("утро", idea="звон будильника")]
        result = await self.ask("привет")
        self.assertEqual(result.text, "утро")
        self.assertEqual(self.model.ask.await_count, 3)

    async def test_gif_cadence_scope_and_direct_request(self):
        await self.service.library.save(-1, "a", "1", 1, "video/mp4", "кот смеётся")
        await self.service.library.save(-1, "b", "2", 1, "video/mp4", "машина")
        reply = await self.ask("ахахах")
        self.assertEqual(reply.gif["id"], "a")
        await self.service.delivered(self.memory, -1, None, 101, reply)
        self.assertFalse((await self.ask("ахаха")).gif)
        self.assertTrue((await self.ask("ахаха", topic=5)).gif)
        self.state.style(-1, 1, "гифки", "нет")
        self.assertFalse((await self.ask("ахаха", topic=5)).gif)
        self.state.style(-1, 1, "стоп", "машина")
        self.model.ask.side_effect = GoydikError("quota")
        direct = await self.ask("скинь гифку")
        self.assertEqual(direct.gif["id"], "a")
        self.assertFalse(direct.alternatives)

    async def test_gif_request_prefers_full_description_even_outside_recent_sixty(self):
        add = self.service.gifs.add
        add(-1, "match", "old", "Котики танцуют в кругу, надпись «эщкере»")
        for i in range(70):
            add(-1, str(i), str(i), "Человек смотрит в камеру")
        add(-1, "partial", "dog", "Пёс пляшет на сцене")
        add(-1, "partial2", "cat", "Кот спит")
        add(-1, "unseen", "blank", " ")
        add(-2, "foreign", "other", "Танцующий кот")
        result = await self.ask("кинь гифку с танцующим котом")
        self.assertEqual(result.gif["id"], "match")
        self.assertFalse(result.alternatives)
        self.assertEqual([g["id"] for g in self.model.ask.await_args.kwargs["gifs"]], ["match"])
        self.assertEqual((await self.ask("гифку с надписью эщкере")).gif["id"], "match")
        self.model.ask.side_effect = GoydikError("quota")
        self.assertEqual((await self.ask("скинь гифку с собачкой")).gif["id"], "partial")
        self.assertIsNotNone((await self.ask("/goydik@unit_bot кинь гифку")).gif)
        self.assertIsNone((await self.ask("кинь гифку с танцующим драконом")).gif)

    async def test_explicit_gif_request_matches_inflected_name_before_prompt_limit(self):
        about = "Мужчина в очках (Женя) молча жуёт"
        self.service.gifs.add(-1, "correct", "old", about)
        for i in range(20):
            self.service.gifs.add(-1, str(i), str(i), "Женщина, выражение недоумения")
        self.memory.remember(4, "Гойдик", f"[гифка: {about}]")
        result = await self.ask("кинь гифку с Женей")
        self.assertEqual(result.gif["id"], "correct")
        self.assertEqual([g["id"] for g in self.model.ask.await_args.kwargs["gifs"]], ["correct"])
        self.assertFalse(result.alternatives)
        self.state.style(-1, 1, "стоп", "Женя")
        self.assertIsNone((await self.ask("кинь гифку с Женей")).gif)

    def add_gif_person(self):
        person = Identity("Женя", "some_name", 88)
        self.db.add(person, "шутка")
        self.db.add_alias(person, "Капитан")
        with self.db.connection(write=True) as db:
            db.execute("UPDATE people SET seed_patterns=? WHERE telegram_id=?",
                       (json.dumps([r"жен[яеюи](?!\w)", "женьк", "женёк", "староста"]), person.telegram_id))
        return person

    async def test_gif_profile_aliases_and_external_description_update(self):
        self.add_gif_person()
        self.state.save_animation(-1, dict(id="file", uid="unique", about="Мужчина в очках"))
        await self.service.library.load(-1)
        self.state.save_animation(-1, dict(id="file", uid="unique", about="Женя жуёт"))
        self.service.library.loaded_at[-1] -= 60
        self.model.ask.side_effect = GoydikError("quota")
        for text in ("кинь гифку с Женей", "скинь гифку с капитаном", "гифку с Женькой", "гифку со старостой"):
            self.assertEqual((await self.ask(text)).gif["id"], "file")
        self.assertIsNone((await self.ask("кинь гифку с женщиной")).gif)
        self.assertIsNone((await self.ask("кинь гифку с женой")).gif)

    async def test_person_gif_as_a_punchline_without_a_request(self):
        person = self.add_gif_person()
        add = self.service.gifs.add
        add(-1, "dance", "d", "Женя танцует")
        add(-1, "snack", "s", "Мужчина в очках (Женя) молча жуёт")
        for i in range(20):
            add(-1, str(i), str(i), "Кот танцует и смеётся")
        for text in ("опять про Женю", "вот это староста выдал", "Капитан как всегда танцует"):
            reply = await self.ask(text)
            self.assertEqual(reply.gif["id"], "dance" if "танцует" in text else "snack")
            options = self.model.ask.await_args.kwargs
            self.assertFalse(options["want_gif"])
            self.assertTrue(all("Женя" in g["about"] for g in options["gifs"]))
        q = Question(-1, 100, True, "Олег", "ну @some_name молодец", None, "ну @some_name молодец",
                     [person], None, self.sender)
        self.assertEqual((await self.service.answer(self.memory, q)).gif["id"], "snack")
        self.assertEqual(self.model.ask.await_count, 4)

    async def test_person_gif_from_recent_subject_or_quote_keeps_the_correct_addressee(self):
        self.add_gif_person()
        self.service.gifs.add(-1, "person", "1", "Женя молча жуёт")
        self.service.gifs.add(-1, "other", "2", "Кот смеётся")
        self.memory.remember(96, "Лена", "староста опять проспал", topic=5)
        self.memory.remember(97, "Олег", "ахаха", topic=5)
        self.memory.remember(98, "Лена", "не по теме", topic=8)
        for text in ("ну он даёт", "ахаха", ""):
            self.assertEqual((await self.ask(text, topic=5)).gif["id"], "person")
            self.assertEqual(self.model.ask.await_args.kwargs["plan"].target_id, 1)
        self.memory.remember(99, "Лена", "@some_name опять проспал", topic=5)
        self.assertEqual((await self.ask("классика", topic=5)).gif["id"], "person")
        self.db.add(Identity("Саша", telegram_id=45), "другая шутка")
        self.service.gifs.add(-1, "sasha", "3", "Саша играет")
        self.assertEqual((await self.ask("ну он и Саша", topic=5)).gif["id"], "sasha")
        q = Question(-1, 100, True, "Лена", "опять про Женю", "прокомментируй", "ну и дела",
                     [], Identity("Лена", telegram_id=45), self.sender, parent=12)
        self.assertEqual((await self.service.answer(self.memory, q)).gif["id"], "person")
        self.assertEqual(self.model.ask.await_args.kwargs["plan"].target_id, 45)

    async def test_gif_subject_does_not_leak_into_unrelated_turns(self):
        self.sender = self.add_gif_person()
        self.service.gifs.add(-1, "person", "1", "Женя жуёт")
        self.memory.remember(95, "Олег", "староста приехал", topic=5)
        self.assertIsNone((await self.ask("ну он даёт", topic=6)).gif)
        self.assertIsNone((await self.ask("идём за пиццей", topic=5)).gif)
        self.memory.remember(96, "Женя", "идём за пиццей", topic=5)
        self.memory.remember(97, "Гойдик", "Женя", topic=5)
        self.assertIsNone((await self.ask("ну он даёт", topic=5)).gif)
        self.memory.remember(98, "Женя", "[гифка: Женя в очках]", topic=5)
        self.assertIsNone((await self.ask("ахаха", topic=5)).gif)
        self.memory.remember(99, "Лена", "Женю уволили", topic=5)
        self.assertIsNone((await self.ask("вот это да", topic=5)).gif)
        self.memory.remember(95, "Олег", "Женя приехал")
        for i in range(96, 99):
            self.memory.remember(i, "Олег", "ахаха")
        self.assertIsNone((await self.ask("ну он даёт")).gif)

    async def test_person_gif_respects_boundaries_and_repeat_limits(self):
        self.add_gif_person()
        self.service.gifs.add(-1, "person", "1", "Женя жуёт")
        for text in ("где Женя?", "как там Женя", "Женя как обычно придёт?", "Женю уволили",
                     "Женя опять опоздал, только текст"):
            self.assertIsNone((await self.ask(text)).gif)
        self.model.ask.return_value = Reply("держись", intent="support")
        self.assertIsNone((await self.ask("староста загрустил")).gif)
        self.model.ask.return_value = Reply("ага")
        reply = await self.ask("староста опять опоздал")
        self.assertEqual(reply.action, "gif")
        await self.service.delivered(self.memory, -1, None, 21, reply)
        self.assertIsNone((await self.ask("Женя опять опоздал")).gif)
        self.memory.remember(21, "Гойдик", "[гифка: Женя жуёт]", topic=5)
        self.memory.remember(22, "Лена", "ага", topic=5)
        self.memory.remember(23, "Олег", "точно", topic=5)
        self.assertIsNone((await self.ask("староста опять опоздал", topic=5)).gif)
        self.memory = Conversation()
        for key, value in (("подколы", "0"), ("гифки", "нет")):
            self.state.style(-1, 0, key, value)
            self.assertIsNone((await self.ask("Женя опять опоздал")).gif)
            self.assertEqual((await self.ask("кинь гифку с Женей")).gif["id"], "person")
            self.state.style(-1, 0, "подколы", "3")

    async def test_gif_shortlist_context_and_emotional_matches(self):
        add = self.service.gifs.add
        add(-1, "emotion", "t", "Шокированная черепаха с выпученными глазами")
        for i in range(20):
            add(-1, str(i), str(i), "Человек смотрит в камеру")
        add(-1, "blank", "blank", "")
        self.memory.remember(1, "Иван", "я в шоке")
        result = await self.ask("кинь гифку")
        self.assertEqual(result.gif["id"], "emotion")
        options = self.model.ask.await_args.kwargs["gifs"]
        self.assertEqual(len(options), IN_PROMPT)
        self.assertTrue(all(g["about"] for g in options))
        self.assertIsNone((await self.ask("привет")).gif)
        self.assertIsNone((await self.ask("ахахаха")).gif)
        self.assertEqual((await self.ask("офигеть")).gif["id"], "emotion")

    async def test_semantic_model_can_choose_when_keywords_do_not_match(self):
        choice = self.service.gifs.add(-1, "a", "cat", "Кот на диване")
        self.service.gifs.add(-1, "b", "bird", "Птица в полёте")
        self.model.ask.return_value = Reply("", gif=choice, action="gif")
        result = await self.ask("кинь гифку с пушистым лежебокой")
        self.assertEqual(result.gif["id"], "a")
        self.assertFalse(result.alternatives)
        self.model.ask.return_value = Reply("нет")
        self.assertIsNone((await self.ask("кинь гифку с динозавром")).gif)

    async def test_empty_collection_and_sticker(self):
        reply = await self.ask("кинь гифку")
        self.assertIn("Кинь одну", reply.text)
        self.assertNotIn("/gif_save", reply.text)
        self.service.gifs.add(-1, "blank", "blank", "")
        self.assertIsNone((await self.ask("кинь гифку")).gif)
        self.model.ask.assert_not_awaited()
        self.memory.remember(4, "Лена", "[стикер]", sticker={"id": "st", "emoji": "😀"})
        self.assertEqual((await self.ask("дай стикер")).sticker, "st")

    async def test_personal_opt_in_and_lore_independent(self):
        fact = {"kind": "интерес", "body": "люблю футбол"}
        self.model.ask.return_value = Reply("да", memory_candidate=fact)
        self.assertIsNone((await self.ask("люблю футбол")).memory_candidate)
        self.state.style(-1, 1, "память", "on")
        self.assertEqual((await self.ask("люблю футбол")).memory_candidate, fact)
        self.assertIsNone((await self.ask("мой пароль футбол")).memory_candidate)
        self.state.style(-1, 1, "память", "off")
        meme = {"kind": "мем", "body": "таблетка | автобус | едем домой | болезнь"}
        self.model.ask.return_value = Reply("да", memory_candidate=meme)
        self.assertIsNone((await self.ask("таблетка")).memory_candidate)
        meme["body"] = "таблетка | автобус | едем домой | экзамен"
        for i in [1, 2]:
            self.memory.remember(i, "Иван", "таблетка приехала")
        self.assertEqual((await self.ask("таблетка")).memory_candidate, meme)
        self.assertFalse(self.state.facts(-1, 1))
        self.assertFalse(self.state.memes(-1))

    async def test_bait_and_protected_intents(self):
        self.assertIsNone(await self.ask("ответишь — значит лох"))
        self.model.ask.assert_not_awaited()
        for text, intent in (("мне очень плохо", "serious"), ("почему не запускается docker?", "technical"),
                             ("почему гифки не работают?", "question"), ("ответь без гифок", "question"),
                             ("ты не понял", "clarify"), ("завтра собес", "support")):
            self.assertEqual(intent_for(text), intent)
            await self.ask(text)
            kwargs = self.model.ask.await_args.kwargs
            self.assertFalse(kwargs["gifs"] or kwargs["joke_context"])
            self.assertEqual(kwargs["plan"].intent, intent)

    def test_context_priorities(self):
        self.memory.remember(1, "А", "начало", topic=2)
        self.memory.remember(2, "А", "ответ", topic=2, parent=1)
        self.memory.remember(3, "А", "футбол", topic=2)
        self.memory.remember(4, "Б", "своё", topic=2, user_id=1)
        for i in range(5, 25):
            self.memory.remember(i, "В", "фон", topic=2)
        self.memory.remember(25, "В", "другая ветка", topic=3)
        lines = self.memory.lines(30, topic=2, query="футбол", parent=2, participants={1})
        self.assertEqual(lines[:4], ["А: начало", "А: ответ", "А: футбол", "Б: своё"])
        self.assertEqual(len(lines), 12)
        self.assertNotIn("В: другая ветка", lines)

    def test_prompt_and_parser_boundaries(self):
        def answer(**fields):
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(fields)}]}}]}

        plan = ReplyPlan(intent="technical", target_id=11)
        system, payload, _ = Prompts().compose("юзер", [], [], [], "", plan)
        self.assertNotIn("юзер", system)
        self.assertEqual(json.loads(payload)["current"], "юзер")
        self.assertIn("проверяемого действия", system)
        self.assertNotIn("Примеры тона", system)
        parse = answer_parser(plan, [{"id": "a"}])
        result = parse(answer(action="gif", gif_id=1, intent="tease", text="git add ."))
        self.assertEqual((result.action, result.text), ("reply", "git add ."))
        with self.assertRaises(TryNext):
            parse(answer(target_id=99, text="мимо"))
        parse = answer_parser(ReplyPlan(joke_ids=(5,)), [{"id": "a"}])
        self.assertEqual(parse(answer(action="gif", gif_id=1)).gif["id"], "a")
        self.assertEqual(parse(answer(action="reaction", reaction="🔥")).reaction, "🔥")
        result = parse(answer(action="gif", gif_id=99, text="ок", used_joke_ids=[42, 5]))
        self.assertEqual((result.action, result.used_joke_ids), ("reply", (5,)))
