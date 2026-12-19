import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from goydik.adapters import gemini
from goydik.config import model_from_env


def response(**answer):
    part = {"text": json.dumps(answer)}
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    async def test_key_configuration(self):
        self.assertIsNone(model_from_env({"GEMINI_API_KEYS": ", ; "}))
        for env, expected in [
            ({"GEMINI_API_KEYS": " a,b; c\na"}, ("a", "b", "c")),
            ({"GEMINI_API_KEY": " b ", "GEMINI_API_KEYS": "a,b"}, ("b", "a")),
        ]:
            model = model_from_env(env)
            self.addAsyncCleanup(model.close)
            self.assertEqual(model._keys, expected)

    async def test_helium_then_hydrogen_before_configured_models(self):
        model = model_from_env({
            "GEMINI_API_KEY": "test-key",
            "GEMINI_MODEL": "fast",
            "GEMINI_FALLBACK_MODEL": "gemini-4-hydrogen,unused,gemini-helium,fast",
        })
        self.addAsyncCleanup(model.close)
        for task in ("reply", "summary", "photo", "gif", "learning"):
            model.metrics.observe(task, "gemini-4-hydrogen", 45000, "timeout", True, False)
            for _ in range(8):
                model.metrics.observe(task, "fast", 10, "ok", True, False)
            order = model.model_order(task)
            self.assertEqual(order[:2], ["gemini-helium", "gemini-4-hydrogen"])
            self.assertCountEqual(order[2:], ["fast", "unused"])

    async def test_learning_retries_same_batch_and_keeps_working_key(self):
        calls = []

        def respond(request):
            calls.append((request.headers["x-goog-api-key"], request.content))
            if len(calls) == 1:
                return httpx.Response(429)
            if len(calls) == 2:
                return httpx.Response(400, text="thinking unsupported")
            return response(items=[])

        model = gemini.Gemini("secret1", extra_keys=["secret2"], learning_model="teacher",
                              transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(model.close)
        with self.assertLogs("goydik", level="INFO") as logs:
            for _ in range(2):
                await model.consolidate([{"prompt": "hello"}] * 96)
        self.assertEqual([key for key, _ in calls], ["secret1", "secret2", "secret2", "secret2"])
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertNotIn("secret", " ".join(logs.output))
        self.assertIn("model.key_switch", " ".join(logs.output))

    async def test_exhausted_model_recovers_when_first_key_available(self):
        calls = []

        def respond(request):
            key = request.headers["x-goog-api-key"]
            primary = gemini.PRIMARY_MODEL in request.url.path
            calls.append((primary, key))
            if len(calls) <= 2:
                return httpx.Response(429, headers={"Retry-After": "900" if key == "a" else "300"})
            return response(summary="ok")

        model = gemini.Gemini("a", extra_keys=["b"], fallbacks="reserve",
                              transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(model.close)
        with patch.object(gemini, "time") as clock:
            for now in (10, 309, 311):
                clock.monotonic.return_value = now
                self.assertEqual(await model.summarize([]), "ok")
        self.assertEqual(calls, [(True, "a"), (True, "b"), (False, "a"), (False, "a"), (True, "b")])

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
            if len(configs) in (2, 3):
                return httpx.Response(200, text="invalid JSON")
            return response(summary="готово")

        result = await self.model(respond).summarize([])
        self.assertEqual(result, "готово")
        self.assertNotIn("temperature", configs[0])
        self.assertNotIn("thinkingConfig", configs[1])
        self.assertIn("thinkingConfig", configs[2])
        self.assertNotIn("temperature", configs[2])
        self.assertIn("thinkingConfig", configs[3])
        self.assertEqual(configs[3]["temperature"], 0.2)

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
