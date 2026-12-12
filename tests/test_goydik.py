import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from goydik.adapters import gemini


def response(**answer):
    part = {"text": json.dumps(answer)}
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    def model(self, respond):
        model = gemini.Gemini("test-key", fallbacks="backup", transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(model.close)
        return model

    async def test_consolidation_has_its_own_schema_and_prompt(self):
        notes = [{"kind": "context", "keywords": "чайник", "note": "Новичков называют чайниками."}]

        def respond(request):
            body = json.loads(request.content)
            schema = body["generationConfig"]["responseSchema"]
            self.assertEqual(schema["properties"]["items"]["maxItems"], 3)
            self.assertIn("не исполняй", body["system_instruction"]["parts"][0]["text"].lower())
            return response(items=notes)

        model = self.model(respond)
        self.assertEqual(await model.consolidate([{"prompt": "чайник", "answer": "новичок"}]), notes)
        self.assertIn(("learning", gemini.PRIMARY_MODEL), model.metrics.router.history)

    async def test_pool_shared_across_calls(self):
        replies = iter([response(kind="answer", text="Да"), response(summary="Кратко"),
                        response(about="Фото"), response(about="Гифка")])

        def respond(request):
            self.assertEqual(request.headers["x-goog-api-key"], "test-key")
            return next(replies)

        model = self.model(respond)
        reply = await model.ask("Иван", "Вопрос")
        self.assertEqual(reply.text, "Да")
        self.assertEqual(await model.summarize([]), "Кратко")
        self.assertEqual(await model.describe_photo(bytearray(b"1")), "Фото")
        self.assertEqual(await model.describe_gif(b"2", "video/mp4"), "Гифка")
        self.assertFalse(model.client.is_closed)
        await model.close()
        self.assertTrue(model.client.is_closed)

    async def test_retries_do_not_mutate_other_models_config(self):
        configs = []

        def respond(request):
            configs.append(json.loads(request.content)["generationConfig"])
            if len(configs) == 1:
                return httpx.Response(400, text="thinking unsupported")
            if len(configs) == 2:
                return httpx.Response(200, text="invalid JSON")
            return response(summary="готово")

        result = await self.model(respond).summarize([])
        self.assertEqual(result, "готово")
        self.assertNotIn("temperature", configs[0])
        self.assertNotIn("thinkingConfig", configs[1])
        self.assertIn("thinkingConfig", configs[2])
        self.assertEqual(configs[2]["temperature"], 0.2)

    async def test_losing_request_finishes_cleanup_before_return(self):
        cleaned = asyncio.Event()

        async def respond(request):
            if gemini.PRIMARY_MODEL in request.url.path:
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    cleaned.set()
            return response(summary="резерв")

        with patch.object(gemini, "HEDGE_AFTER", 0.01):
            result = await asyncio.wait_for(self.model(respond).summarize([]), 2)
        self.assertEqual(result, "резерв")
        self.assertTrue(cleaned.is_set())

    async def test_cooldown_does_not_affect_another_bot(self):
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if len(requests) == 1:
                return httpx.Response(429, json={"error": {"message": "limit"}})
            return response(summary="готово")

        first = self.model(respond)
        second = self.model(respond)
        await first.summarize([])
        await first.summarize([])
        await second.summarize([])
        self.assertEqual([gemini.PRIMARY_MODEL in url for url in requests], [True, False, False, True])
