import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image
from telegram import Update
from telegram.request import HTTPXRequest

import bot
from goydik.application.ports import Reply


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_private_chat_group_mention_and_summary(self):
        user = {"id": 11, "is_bot": False, "first_name": "Иван"}
        me = {"id": 42, "is_bot": True, "first_name": "Гойдик", "username": "unit_bot"}
        sent = []

        async def telegram_api(self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            if endpoint == "getMe":
                result = me
            elif endpoint in ("setMyCommands", "sendChatAction"):
                result = True
            elif endpoint == "sendMessage":
                params = request_data.parameters
                sent.append(params["text"])
                result = {"message_id": 100 + len(sent), "date": 123, "from": me, "text": params["text"],
                          "chat": {"id": params["chat_id"], "type": "private"}}
            else:
                raise AssertionError(endpoint)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        async def dispatch(i, chat_id, text):
            entities = []
            if text.startswith(("/", "@")):
                kind = "bot_command" if text.startswith("/") else "mention"
                entities = [{"type": kind, "offset": 0, "length": len(text.split()[0])}]
            chat = {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}
            message = {"message_id": i, "date": 123, "from": user, "chat": chat, "text": text, "entities": entities}
            await app.process_update(Update.de_json({"update_id": i, "message": message}, app.bot))

        model = AsyncMock()
        model.ask.return_value = Reply("Ответ")
        model.summarize.return_value = "Сводка"
        with tempfile.TemporaryDirectory() as tmp, patch.object(HTTPXRequest, "do_request", telegram_api), \
                patch.object(bot, "model_from_env", return_value=model):
            env = {"GOYDIK_DB_PATH": str(Path(tmp) / "bot.sqlite3"), "JOKE_ADMIN_CHAT_ID": "11",
                   "GOYDIK_OUTBOX_DIR": str(Path(tmp) / "outbox")}
            app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                await dispatch(1, -22, "/joke_add общий | запрещено")
                self.assertEqual(sent, [])
                await dispatch(2, 11, "/joke_add общий | тест")
                self.assertIn("Добавлен прикол", sent[-1])
                await dispatch(3, 11, "привет")
                self.assertIn("тест", model.ask.await_args.kwargs["joke_context"])
                self.assertEqual(sent[-1], "Ответ")
                await dispatch(4, -22, "всем привет")
                await dispatch(5, -22, "@unit_bot как дела")
                self.assertEqual(model.ask.await_args.kwargs["lines"], ["Иван: всем привет"])
                await dispatch(6, -22, "/briefly 2")
                self.assertIn("Сводка", sent[-1])
                model.summarize.assert_awaited_once_with([("Иван", "всем привет"), ("Иван", "как дела")])
                await dispatch(7, 11, "/jokes")
                self.assertEqual(sent[-1], "Управление приколами")
            await app.post_shutdown(app)
        model.close.assert_awaited_once()

    async def test_photo_through_dispatcher_and_graceful_shutdown(self):
        image = io.BytesIO()
        Image.new("RGB", (20, 20), "orange").save(image, format="PNG")
        user = {"id": 11, "is_bot": False, "first_name": "Иван"}
        message = {"message_id": 1, "date": 123, "chat": {"id": 11, "type": "private"}, "from": user}
        photo = {"file_id": "original", "file_unique_id": "image", "width": 20, "height": 20}
        uploads = []
        requests = []

        async def telegram_api(self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            requests.append(endpoint)
            if endpoint == "getMe":
                result = {"id": 42, "is_bot": True, "first_name": "Bot", "username": "unit_bot"}
            elif endpoint in ("setMyCommands", "sendChatAction"):
                result = True
            elif endpoint == "getFile":
                result = {**photo, "file_path": "photo.png"}
            elif endpoint == "photo.png":
                return 200, image.getvalue()
            elif endpoint == "sendAnimation":
                if request_data.multipart_data:
                    _, handle, _ = request_data.multipart_data["animation"]
                    uploads.append(handle.read(3))
                else:
                    uploads.append(request_data.parameters["animation"])
                result = {**message, "animation": {**photo, "file_id": "cached", "duration": 2}}
            else:
                raise AssertionError(endpoint)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        with tempfile.TemporaryDirectory() as tmp, patch.object(HTTPXRequest, "do_request", telegram_api):
            env = {"GOYDIK_DB_PATH": str(Path(tmp) / "bot.sqlite3"), "GEMINI_API_KEY": "test-key"}
            model = bot.model_from_env(env)
            with patch.object(bot, "model_from_env", return_value=model):
                app = bot.build_app("42:test", env=env)
            async with app:
                await app.post_init(app)
                client = model.client
                await app.start()
                try:
                    for i in (1, 2):
                        data = {"update_id": i, "message": {**message, "message_id": i, "photo": [photo]}}
                        await app.process_update(Update.de_json(data, app.bot))
                finally:
                    await app.stop()
            await app.post_shutdown(app)
        self.assertTrue(client.is_closed)
        self.assertEqual(requests.count("getFile"), 1)
        self.assertEqual(uploads, [b"GIF", "cached"])
