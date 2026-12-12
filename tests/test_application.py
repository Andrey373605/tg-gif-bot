"""Use cases run without Telegram, a database, or an HTTP client."""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from goydik.application.chat import ChatService, Question
from goydik.application.media import MediaService
from goydik.application.ports import GroupHistory, GroupSource, JokeRepository, LanguageModel, Reply
from goydik.application.summaries import SummaryRequest, SummaryService, SummarySession
from goydik.domain.conversation import Conversation
from goydik.domain.history import Entry
from goydik.domain.jokes import Identity, JokeContext


class ChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.memory = Conversation()
        self.model = AsyncMock(spec=LanguageModel)
        self.store = Mock(spec=JokeRepository)
        self.store.context_details.return_value = JokeContext("досье", None, 0, 0)
        self.service = ChatService(self.model, self.store)
        self.question = Question(100, 8, False, "Паша", "Привет", None, "Привет", [], None, Identity("Паша"))

    async def test_private_history_belongs_to_conversation(self):
        self.model.ask.return_value = Reply("Здорово")
        await self.service.answer(self.memory, self.question)
        self.assertEqual(self.memory.private, ["Паша: Привет", "Гойдик: Здорово"])
        self.assertEqual(self.model.ask.await_args.kwargs["lines"], [])
        self.assertEqual(self.model.ask.await_args.kwargs["joke_context"], "досье")
        self.model.ask.return_value = None
        await self.service.answer(self.memory, self.question)
        self.assertEqual(self.model.ask.await_args.kwargs["lines"], self.memory.private)
        self.assertEqual(len(self.memory.private), 2)

    async def test_group_only_offers_fresh_gifs_and_forgets_bait(self):
        self.memory.remember(7, "Паша", "[гифка: кот]")
        self.memory.remember(8, "Паша", "ловушка")
        self.service.gifs.add(100, "1", "a", "кот")
        self.service.gifs.add(100, "2", "b", "пёс")
        self.service.gifs.add(200, "3", "c", "другой чат")
        self.model.ask.return_value = None
        await self.service.answer(self.memory, replace(self.question, in_group=True, caller_text="кинь гифку"))
        args = self.model.ask.await_args.kwargs
        self.assertTrue(args["want_gif"])
        self.assertEqual([gif["id"] for gif in args["gifs"]], ["2"])
        self.assertEqual(args["lines"], ["Паша: [гифка: кот]"])
        self.assertEqual(self.memory.lines(None), args["lines"])

    async def test_descriptions_are_cached_per_chat(self):
        download = AsyncMock(return_value=b"data")
        self.model.describe_photo.side_effect = ["личное", "общее"]
        for chat_id, expected in [(1, "личное"), (1, "личное"), (2, "общее")]:
            about = await self.service.describe_photo(chat_id, "file", "uid", "", download)
            self.assertEqual(about, expected)
        self.assertEqual(download.await_count, 2)


class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_mode_controls_output_format(self):
        processor = Mock()
        service = MediaService(processor)
        processor.is_image.return_value = True
        image = await service.from_link("example.org/photo", Path("folder"), allow_image=True)
        processor.download.assert_called_once_with("https://example.org/photo", Path("folder"),
                                                   prefer_video=True, video_only=False)
        self.assertTrue(image.animation)
        processor.convert.assert_called_once()
        processor.is_image.return_value = False
        video = await service.from_link("https://example.org/file", Path("folder"))
        self.assertFalse(video.animation)
        processor.prepare_video.assert_called_once()


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.request = SummaryRequest(100, True, 5, 11, 40, now)
        self.session = SummarySession()
        self.history = self.session.history
        self.history.record(Entry(37, 5, 2, "Олег", now, "Привет"))
        self.history.record(Entry(38, 6, 3, "Аня", now, "Другая тема"))
        self.model = AsyncMock(spec=LanguageModel)
        self.model.summarize.return_value = "Сводка"
        self.service = SummaryService(self.model, None)

    async def test_checkpoint_only_after_delivery_and_duplicate_suppression(self):
        with self.assertRaises(OSError):
            async with self.service.prepare(self.session, self.request) as text:
                self.assertIn("Сводка", text)
                async with self.service.prepare(self.session, self.request) as duplicate:
                    self.assertIn("ещё готовится", duplicate)
                raise OSError("delivery failed")
        self.assertFalse(self.history.checkpoints)
        self.model.summarize.assert_awaited_once_with([("Олег", "Привет")])
        async with self.service.prepare(self.session, self.request):
            self.assertFalse(self.history.checkpoints)
        self.assertEqual(self.history.checkpoints[(5, 11)], 37)

    async def test_explicit_count_uses_local_messages_without_moving_checkpoint(self):
        self.service.groups = AsyncMock(spec=GroupSource)
        async with self.service.prepare(self.session, replace(self.request, count=1)) as text:
            self.assertIn("Сводка", text)
        self.service.groups.recent_messages.assert_not_awaited()
        self.assertFalse(self.history.checkpoints)

    async def test_private_backfill_respects_visibility_and_is_not_cached(self):
        source = self.service.groups = AsyncMock(spec=GroupSource)
        now = self.request.now
        source.recent_messages.return_value = GroupHistory([
            Entry(34, 5, 2, "Олег", now - timedelta(hours=2), "Скрыто"),
            Entry(35, 5, 2, "Олег", now, "Доступно"),
        ], False, visible_since=now - timedelta(hours=1), retry_after=61)
        async with self.service.prepare(self.session, self.request) as text:
            self.assertIn("2 мин", text)
        self.model.summarize.assert_awaited_once_with([("Олег", "Доступно"), ("Олег", "Привет")])
        self.assertNotIn(35, self.history.messages)
        self.assertFalse(self.history.checkpoints)
