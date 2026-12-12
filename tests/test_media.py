import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image, ImageSequence
from telegram.error import BadRequest

from goydik.adapters import conversion as tg_gif, links
from goydik.handlers import media


class ConversionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_solid_color_is_animated_and_nearly_unchanged(self):
        src = self.root / "solid.png"
        Image.new("RGB", (300, 150), "white").save(src)
        with Image.open(tg_gif.convert(src, self.root, 2, 100, 10)) as gif:
            self.assertEqual(gif.size, (100, 50))
            self.assertEqual(gif.n_frames, 20)
            for frame in ImageSequence.Iterator(gif):
                self.assertEqual(frame.info["duration"], 100)
                self.assertGreaterEqual(min(frame.convert("RGB").getpixel((0, 0))), 254)

    def test_animated_timing_and_pixel_budget(self):
        frames = [Image.new("RGB", (20, 10), color) for color in ("red", "blue", "green")]
        for extension in ("gif", "webp"):
            src = self.root / f"animation.{extension}"
            frames[0].save(src, save_all=True, append_images=frames[1:], duration=[40, 100, 200])
            with Image.open(tg_gif.convert(src, self.root, 2, 480, 10)) as gif:
                self.assertEqual([frame.info["duration"] for frame in ImageSequence.Iterator(gif)], [40, 100, 200])
        with patch.object(tg_gif, "MAX_ANIMATION_PIXELS", 400), self.assertRaises(tg_gif.AnimationTooLarge):
            tg_gif.convert(src, self.root, 2, 480, 10)

    def test_real_ffmpeg_trims_before_palette_generation(self):
        src = self.root / "clip.mp4"
        subprocess.run([tg_gif.FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=128x72:rate=10", "-t", "3", str(src)], check=True)
        with patch.object(tg_gif, "MAX_VIDEO_SECONDS", 1):
            with Image.open(tg_gif.convert(src, self.root, 2, 64, 10)) as gif:
                self.assertEqual(gif.n_frames, 10)
                self.assertEqual(gif.size, (64, 36))

    @patch.object(links, "check_public")
    def test_download_size_checked_before_and_during_stream(self, _):
        for headers in ({"content-length": "1234"}, {}):
            def respond(request):
                return httpx.Response(200, headers={"content-type": "video/mp4", **headers},
                                      stream=httpx.ByteStream(b"12345"))

            with httpx.Client(transport=httpx.MockTransport(respond)) as client, patch.object(links, "MAX_BYTES", 4):
                with self.assertRaises(links.LinkError):
                    links.fetch(client, "https://example.org/clip", self.root)
                if headers:
                    self.assertFalse((self.root / "link.mp4").exists())


class MediaQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_queue_is_bounded_serial_and_recovers_after_failure(self):
        tasks = []
        events = []
        queue = media.MediaQueue()

        def create_task(coro, update):
            tasks.append(asyncio.create_task(coro))

        async def handler(update, context):
            events.append(("start", update.id))
            await asyncio.sleep(0)
            events.append(("end", update.id))
            if update.id == 0:
                raise ValueError("test")

        context = SimpleNamespace(application=SimpleNamespace(create_task=create_task))
        message = SimpleNamespace(reply_text=AsyncMock())
        submit = queue.wrap(handler)
        for i in range(media.MAX_JOBS + 1):
            await submit(SimpleNamespace(id=i, message=message), context)
        await queue.wrap(handler, silent=True)(SimpleNamespace(message=message), context)
        message.reply_text.assert_awaited_once()
        self.assertEqual(len(tasks), media.MAX_JOBS)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertIsInstance(results[0], ValueError)
        self.assertEqual(events, [(step, i) for i in range(media.MAX_JOBS) for step in ("start", "end")])
        self.assertEqual(queue._pending, 0)

    async def test_cache_scoped_to_chat_and_recovers_from_expired_id(self):
        handlers = media.MediaHandlers(AsyncMock())
        context = SimpleNamespace(bot=AsyncMock())
        msg = SimpleNamespace(chat_id=1, reply_animation=AsyncMock())
        item = SimpleNamespace(file_size=20, file_unique_id="same", file_id="original")
        sent = SimpleNamespace(animation=SimpleNamespace(file_id="converted"))
        with patch.object(handlers, "convert_and_reply", return_value=sent) as convert:
            await handlers.gif_from_media(msg, item, ".png", context)
            await handlers.gif_from_media(msg, item, ".png", context)
            msg.reply_animation.assert_awaited_once_with("converted")
            convert.assert_awaited_once()
            msg.reply_animation.side_effect = BadRequest("expired")
            await handlers.gif_from_media(msg, item, ".png", context)
            self.assertEqual(convert.await_count, 2)
            msg.chat_id = 2
            await handlers.gif_from_media(msg, item, ".png", context)
            self.assertEqual(convert.await_count, 3)
