import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram import Update
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop
from telegram.request import HTTPXRequest

import bot
from goydik.adapters.database import JokeStore
from goydik.adapters.state import StateStore
from goydik.application.chat import ChatService
from goydik.application.library import GifLibrary
from goydik.application.ports import Reply
from goydik.domain.gifs import MAX_SIZE
from goydik.domain.conversation import Conversation
from goydik.handlers.chat import ChatHandlers
from goydik.handlers.memory import MemoryHandlers


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = JokeStore(Path(tmp.name) / "test.sqlite3", seed=None)
        self.db.initialize()
        self.store = StateStore(self.db)
        self.handler = MemoryHandlers(self.store)
        self.msg = NS(chat_id=-1, chat=NS(id=-1, type="group"), sender_chat=None, reply_to_message=None,
                      has_protected_content=False, forward_origin=None, from_user=NS(id=1, is_bot=False),
                      reply_text=AsyncMock(return_value=NS(message_id=52)))
        self.context = NS(user_data={}, chat_data=NS(conversation=Conversation()), bot=NS(username="unit_bot",
                                                                         get_chat_member=AsyncMock()))

    async def command(self, text):
        self.msg.text = text
        self.context.args = text.split()[1:]
        await self.handler.command(NS(message=self.msg), self.context)

    async def click(self, actor, action="yes", token=None):
        token = token or next(iter(self.handler.drafts))
        query = NS(message=self.msg, from_user=NS(id=actor), data=f"mem:{token}:{action}",
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        await self.handler.callback(NS(callback_query=query), self.context)
        return query

    async def test_reply_owner_edit_replay_and_erase(self):
        self.msg.reply_to_message = NS(from_user=NS(id=2, is_bot=False), chat_id=-1, sender_chat=None,
                                      text="обещаю дописать")
        await self.command("/remember")
        token = next(iter(self.handler.drafts))
        await self.click(1)
        self.assertFalse(self.store.facts(-1, 2))
        await self.click(2, "edit")
        self.msg.reply_to_message = NS(message_id=52)
        self.msg.from_user.id = 2
        self.msg.text = "дописать лабу"
        with self.assertRaises(ApplicationHandlerStop):
            await self.handler.edited_text(NS(message=self.msg), self.context)
        await self.click(2, token=token)
        self.assertFalse(self.store.facts(-1, 2))
        await self.click(2)
        fact, = self.store.facts(-1, 2)
        self.assertEqual((fact.body, fact.kind), ("дописать лабу", "обещание"))
        self.assertFalse(self.store.facts(-1, 1))
        await self.command("/style имя Саша")
        await self.command("/forgetme")
        await self.click(2, "no")
        self.assertTrue(self.store.facts(-1, 2))
        await self.command("/forgetme")
        await self.click(2)
        self.assertFalse(self.store.facts(-1, 2))
        self.assertFalse(self.store.style(-1, 2).name)

    async def test_lore_is_moderated(self):
        await self.command("/lore add чайник | новичок | игра | работа")
        await self.click(3)
        self.assertFalse(self.store.memes(-1))
        await self.click(1)
        self.assertEqual(self.store.memes(-1)[0].name, "чайник")

    async def test_events_require_opt_in_and_confirmation(self):
        async def event(text):
            self.msg.text = text
            await self.handler.observe_event(NS(message=self.msg), self.context)
        await event("завтра экзамен")
        self.assertFalse(self.handler.drafts)
        await self.command("/memory on")
        await event("я завтра иду к врачу")
        self.assertFalse(self.handler.drafts)
        await event("завтра экзамен")
        self.assertFalse(self.store.facts(-1, 1))
        await self.click(1)
        self.assertEqual(self.store.facts(-1, 1)[0].kind, "событие")

    async def test_backfill_updates_multiple_chats_and_skips_failed_or_existing_rows(self):
        for chat, uid, about, size in [
            (-2, "gone", "", 0), (-2, "old", "", 0), (-1, "old", "", 25),
            (-1, "manual", "ручное описание", 25), (-1, "large", "", MAX_SIZE + 1),
        ]:
            self.store.save_animation(chat, dict(id=uid, uid=uid, about=about, size=size, mime="video/mp4"))

        async def download(bot, file_id):
            if file_id == "gone":
                raise BadRequest("wrong file identifier")
            return b"fake"

        model = AsyncMock()
        model.describe_gif.return_value = "кот смеётся"
        service = ChatService(model, self.db, self.store, GifLibrary(self.store))
        handler = ChatHandlers(service, None, self.handler)
        original = self.store.undescribed_animations
        with patch.object(self.store, "undescribed_animations", side_effect=lambda after: original(after, limit=1)), \
                patch("goydik.handlers.chat.download_file", side_effect=download), \
                patch("goydik.handlers.chat.BACKFILL_SPACING", 0):
            await handler.backfill_once(None)
        self.assertEqual(model.describe_gif.await_count, 2)
        restarted = StateStore(self.db)
        self.assertEqual({g["uid"]: g["about"] for g in restarted.animations(-2)},
                         {"gone": "", "old": "кот смеётся"})
        self.assertEqual({g["uid"]: g["about"] for g in restarted.animations(-1)},
                         {"old": "кот смеётся", "manual": "ручное описание", "large": ""})

    async def test_expired_file_falls_back_to_another_allowed_gif(self):
        handler = ChatHandlers(AsyncMock(), None, self.handler)
        self.msg.reply_animation = AsyncMock(side_effect=[BadRequest("wrong file identifier"), NS(message_id=12)])
        backup = {"uid": "b", "id": "second"}
        reply = Reply("кот", {"uid": "a", "id": "old"}, intent="gif", alternatives=(backup,))
        sent, selected = await handler.send_gif(self.msg, reply)
        self.assertEqual((sent.message_id, selected), (12, backup))
        self.msg.reply_animation.assert_awaited_with("second", caption=None)
        handler.service.library.discard.assert_awaited_once_with(-1, "a")

    async def test_telegram_sends_animation_after_restart_despite_text_only_model(self):
        chat = {"id": -1, "type": "supergroup", "title": "Чат"}
        me = {"id": 42, "is_bot": True, "first_name": "Гойдик", "username": "unit_bot"}
        msg = {"date": 123, "from": {"id": 1, "is_bot": False, "first_name": "Иван"}, "chat": chat}
        anim = {"file_id": "file1", "file_unique_id": "unique1", "width": 20, "height": 20, "duration": 1}
        gif = {**msg, "message_id": 1, "animation": anim}
        requests = []

        async def telegram_api(self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            if endpoint == "getMe":
                result = me
            elif endpoint in ("setMyCommands", "sendChatAction"):
                result = True
            elif endpoint in ("sendMessage", "sendAnimation"):
                params = request_data.parameters
                requests.append((endpoint, params))
                result = {**msg, "message_id": 101 + len(requests), "from": me}
                if endpoint == "sendAnimation":
                    result["animation"] = anim
                else:
                    result["text"] = params["text"]
            else:
                raise AssertionError(endpoint)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        async def dispatch(message):
            data = {"update_id": message["message_id"], "message": message}
            await app.process_update(Update.de_json(data, app.bot))

        model = AsyncMock()
        model.ask.return_value = Reply("держи")
        env = {"GOYDIK_DB_PATH": str(self.db.path), "ADMIN_USER_ID": "1"}
        with patch.object(HTTPXRequest, "do_request", telegram_api), patch.object(bot, "model_from_env", return_value=model):
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                await dispatch(gif)
                self.assertEqual(self.store.animations(-1)[0]["id"], "file1")
                await dispatch({**msg, "message_id": 2, "text": "/gif_save кот смеётся", "reply_to_message": gif,
                                "entities": [{"type": "bot_command", "offset": 0, "length": 9}]})
                self.assertEqual(self.store.animations(-1)[0]["about"], "")
                self.assertFalse(requests)
                private = {**msg, "chat": {"id": 1, "type": "private"}}
                await dispatch({**private, "message_id": 10, "text": "/scope -1",
                                "entities": [{"type": "bot_command", "offset": 0, "length": 6}]})
                await dispatch({**private, "message_id": 11, "text": "/gif_save кот смеётся",
                                "reply_to_message": {**gif, "chat": private["chat"]},
                                "entities": [{"type": "bot_command", "offset": 0, "length": 9}]})
                self.assertEqual(self.store.animations(-1)[0]["about"], "кот смеётся")
            await app.post_shutdown(app)
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                await dispatch({**msg, "message_id": 3, "text": "@unit_bot кинь гифку",
                                "entities": [{"type": "mention", "offset": 0, "length": 9}]})
                self.assertEqual(model.ask.await_args.kwargs["gifs"][0]["about"], "кот смеётся")
                self.assertEqual(requests[-1][0], "sendAnimation")
                self.assertEqual(requests[-1][1]["animation"], "file1")
                model.describe_gif.assert_not_awaited()
            await app.post_shutdown(app)
