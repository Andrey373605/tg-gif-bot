"""Gemini prompts, structured response parsing and per-client model fallback."""
import asyncio
import json
import logging
import math
import re
import time
from base64 import b64encode

import httpx

from goydik.adapters.prompts import ACTIONS, ANSWER_SCHEMA, Prompts
from goydik.domain.dialogue import INTENTS, PROTECTED, REACTIONS, ReplyPlan, intent_for
from goydik.application.metrics import ModelMetrics
from goydik.application.ports import GoydikError, Reply
from goydik.domain.conversation import question_line
from goydik.domain.memory import allowed_candidate
from goydik.domain.group_learning import KINDS as GROUP_KINDS, MAX_ITEMS
from goydik.domain.training import MAX_NOTES

log = logging.getLogger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PRIMARY_MODEL = "gemini-helium"
PRIORITY_MODELS = (PRIMARY_MODEL, "gemini-4-hydrogen")
DEFAULT_FALLBACK = "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite"
# Overloaded (503), internal error (500) or this model's free quota is over (429):
# another model may still answer
RETRY_STATUSES = {429, 500, 502, 503, 504}
RECENT_OWN = 4  # Гойдик's last answers quoted back to him as "already used"
MAX_REPLY = 4000  # Telegram limit is 4096

LEARNING_SCHEMA = {"type": "OBJECT", "required": ["items"], "properties": {
    "items": {"type": "ARRAY", "maxItems": 3, "items": {
        "type": "OBJECT", "required": ["kind", "keywords", "note"], "properties": {
            "kind": {"type": "STRING", "enum": ["humor", "context"]},
            "keywords": {"type": "STRING"}, "note": {"type": "STRING"},
        },
    }},
}}
GROUP_SCHEMA = {"type": "OBJECT", "required": ["items"], "properties": {
    "items": {"type": "ARRAY", "maxItems": 3, "items": {
        "type": "OBJECT", "required": ["case", "phrase", "meaning", "when"], "properties": {
            "case": {"type": "INTEGER"}, "phrase": {"type": "STRING"},
            "meaning": {"type": "STRING"}, "when": {"type": "STRING"},
        },
    }},
}}
GROUP_LEARNING_SCHEMA = {"type": "OBJECT", "required": ["items"], "properties": {
    "items": {"type": "ARRAY", "maxItems": MAX_ITEMS, "items": {
        "type": "OBJECT", "required": ["kind", "key", "meaning", "when", "sources"], "properties": {
            "kind": {"type": "STRING", "enum": list(GROUP_KINDS)},
            "key": {"type": "STRING"}, "meaning": {"type": "STRING"}, "when": {"type": "STRING"},
            "sources": {"type": "ARRAY", "minItems": 2, "maxItems": 6, "items": {"type": "INTEGER"}},
        },
    }},
}}
DESCRIBE_SCHEMA = {"type": "OBJECT", "properties": {"about": {"type": "STRING"}}, "required": ["about"]}
SUMMARY_SCHEMA = {"type": "OBJECT", "properties": {"summary": {"type": "STRING"}}, "required": ["summary"]}
BLOCKED = "не-не, про это я даже бухой говорить не буду 🙅"
TIRED = "гойдик перебрал, дай ему минутку отдышаться 🥴"
BROKEN = "гойдик упал под стол, попробуй чуть позже 😵"
SLOW = "гойдик задумался и уснул прямо за столом 😴 спроси ещё раз"

TIMEOUT = 45  # seconds per request
HEDGE_AFTER = 12  # no answer by then: ask the next model too and take whichever answers first
BUSY_FOR = 300  # an overloaded model goes to the back of the queue for this many seconds
DAILY_QUOTA_PAUSE = 3600  # out of free requests for today: re-check the model hourly
THINKING_LEVEL = "low"  # keeps chat replies and media descriptions quick


class TryNext(Exception):
    """This model can't answer right now, another one may."""

    def __init__(self, user_text, outcome="invalid"):
        self.outcome = outcome
        super().__init__(user_text)
        self.user_text = user_text


class Gemini:
    def __init__(self, api_key, preferred="", fallbacks=DEFAULT_FALLBACK, *, transport=None, metrics=None,
                 learning_model="", extra_keys=()):
        self.metrics = metrics or ModelMetrics()
        models = [*PRIORITY_MODELS, preferred, *fallbacks.split(",")]
        self.models = tuple(dict.fromkeys(m.strip() for m in models if m.strip()))
        self.learning_model = learning_model.strip()
        self.busy_until = {}
        self.quota_until = {}
        self._keys = tuple(dict.fromkeys((api_key, *extra_keys)))
        self._key_until = {}
        self._active_key = {}
        log.info("model.keys count=%d", len(self._keys))
        self.prompts = Prompts()
        self.client = httpx.AsyncClient(
            timeout=TIMEOUT, transport=transport,
            limits=httpx.Limits(keepalive_expiry=60, max_keepalive_connections=8),
        )

    async def close(self):
        await self.client.aclose()
        await self.metrics.close()

    async def ask(self, author, text, *, lines=(), gifs=(), note=None, want_gif=False, joke_context="",
                  trace=None, plan=None):
        plan = plan or ReplyPlan(intent="gif" if want_gif else intent_for(text), prefer_gif=want_gif)
        if plan.intent in PROTECTED:
            gifs, joke_context = [], ""
        system, payload, mood = self.prompts.compose(
            question_line(author, text, note), lines, gifs, own_answers(lines), joke_context, plan,
        )
        body = request_body(system, payload, ANSWER_SCHEMA, temperature=0.35 if plan.intent in PROTECTED else 1.05)
        answer = await self.generate(body, answer_parser(plan, gifs))
        if answer and answer.action == "reply" and (
            (answer.intent not in PROTECTED and plan.intent not in PROTECTED)
            or answer.intent == plan.intent == "question"
        ):
            answer = answer._replace(tone=mood)
        if trace is not None:
            trace.update(kind=answer.intent if answer else "bait", mood=mood)
        return answer

    async def summarize(self, messages):
        transcript = [{"author": author, "text": text} for author, text in messages]
        body = request_body(self.prompts.parts["summary"], json.dumps(transcript, ensure_ascii=False), SUMMARY_SCHEMA, temperature=0.2)
        return await self.generate(body, parse_summary, task="summary")

    async def consolidate(self, turns):
        size = min(MAX_NOTES, max(3, (len(turns) + 7) // 8))
        schema = {**LEARNING_SCHEMA, "properties": {"items": {
            **LEARNING_SCHEMA["properties"]["items"], "maxItems": size,
        }}}
        body = request_body(self.prompts.parts["learn"], json.dumps(turns, ensure_ascii=False),
                            schema, temperature=0.2)
        return await self.generate(body, parse_learning, task="learning")

    async def interpret_jokes(self, cases):
        body = request_body(self.prompts.parts["group_humor"], json.dumps(cases, ensure_ascii=False),
                            GROUP_SCHEMA, temperature=0.2)
        return await self.generate(body, parse_learning, task="learning")

    async def study_group(self, messages, known):
        payload = json.dumps(dict(messages=messages, known=known), ensure_ascii=False)
        body = request_body(self.prompts.parts["group_learning"], payload, GROUP_LEARNING_SCHEMA, temperature=0.2)
        return await self.generate(body, parse_learning, task="learning")

    async def describe_gif(self, data, mime_type, hint=""):
        """A short description of a GIF (its video bytes) for picking it as a reaction later.
        `hint`: what's known besides the picture, like its caption or file name."""
        return await self._describe("gif", data, mime_type, hint)

    async def describe_photo(self, data, mime_type="image/jpeg", hint=""):
        """What's on a picture sent to Гойдик, text on it included (screenshots, memes)."""
        return await self._describe("photo", data, mime_type, hint)

    async def _describe(self, task, data, mime_type, hint):
        prompt = self.prompts.parts[task]
        content = [
            {"inline_data": {"mime_type": mime_type, "data": b64encode(data).decode()}},
            {"text": hint or "(без подписи)"},
        ]
        body = request_body(prompt, content, DESCRIBE_SCHEMA, temperature=0.2)
        return await self.generate(body, parse_about, task=task)

    def task_models(self, task):
        if task == "learning":
            if self.learning_model:
                return (self.learning_model,)
            return tuple(m for m in self.models if not m.endswith("-lite"))
        return self.models

    def model_order(self, task):
        now = time.monotonic()
        busy = {model for model, until in self.busy_until.items() if until > now}
        models = self.task_models(task)
        if task == "learning":
            order = [m for m in models if m not in busy]
        else:
            order = self.metrics.order(models, task, busy, fixed_count=len(PRIORITY_MODELS))
        return [m for m in order if self.quota_until.get(m, 0) <= now]

    async def generate(self, body, parse, *, task="reply"):
        """Ask models[0]; if it fails, or is silent for HEDGE_AFTER seconds, ask the next one too.
        The first proper answer wins, the rest are cancelled."""
        queue = self.model_order(task)
        log.info("model.queue task=%s order=%s", task, ",".join(queue) or "paused")
        if not queue:
            raise GoydikError(TIRED)
        running = set()
        error = BROKEN

        def start_next():
            while queue and self.quota_until.get(queue[0], 0) > time.monotonic():
                queue.pop(0)
            if not queue:
                return
            model = queue.pop(0)
            # Only generationConfig is modified by model-specific retries.
            request = {**body, "generationConfig": body["generationConfig"].copy()}
            running.add(asyncio.create_task(self._try_keys(model, request, parse, task, bool(running))))

        start_next()
        try:
            while running:
                wait = HEDGE_AFTER if queue and task != "learning" else None
                done, _ = await asyncio.wait(running, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    start_next()  # current model is taking too long, don't just wait for it
                    continue
                for completed in done:
                    running.discard(completed)
                    try:
                        return completed.result()
                    except TryNext as e:
                        error = e.user_text
                        if queue and not running:
                            start_next()
            raise GoydikError(error)
        finally:
            for pending in running:
                pending.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)

    async def _try_keys(self, model, body, parse, task, parallel):
        start = self._active_key.get(model, 0)
        for offset in range(len(self._keys)):
            slot = (start + offset) % len(self._keys)
            if self._key_until.get((model, slot), 0) > time.monotonic():
                continue
            if self._active_key.get(model, 0) != slot:
                self._active_key[model] = slot
                log.info("model.key_switch model=%s task=%s slot=%d", model, task, slot + 1)
            try:
                return await self._measured(model, body, parse, task, parallel, slot)
            except TryNext as error:
                if error.outcome != "429":
                    raise
        raise TryNext(TIRED, "429")

    async def _measured(self, model, body, parse, task, parallel, slot):
        started = time.monotonic()
        outcome = "error"
        try:
            result = await self._attempt(model, body, parse, slot)
            outcome = "ok"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except TryNext as error:
            outcome = error.outcome
            raise
        except GoydikError as error:
            outcome = "blocked" if str(error) == BLOCKED else "error"
            raise
        finally:
            elapsed = round(1000 * (time.monotonic() - started))
            self.metrics.observe(task, model, elapsed, outcome, model != self.task_models(task)[0],
                                 parallel, key_slot=slot + 1)

    async def _attempt(self, model, body, parse, slot):
        """One model's parsed answer; TryNext if another model may still help, GoydikError if not."""
        url = API_URL.format(model=model)
        headers = {"x-goog-api-key": self._keys[slot]}
        if model in PRIORITY_MODELS:
            body["generationConfig"].pop("temperature", None)  # Helium and Hydrogen use their own sampling settings
        try:
            r = await self.client.post(url, json=body, headers=headers)
            if r.status_code == 400 and "thinking" in r.text.lower():
                # This model doesn't know the level: ask with its defaults
                log.warning("model %s rejected thinkingLevel=%s, retrying without it", model, THINKING_LEVEL)
                body["generationConfig"].pop("thinkingConfig", None)
                r = await self.client.post(url, json=body, headers=headers)
        except httpx.TimeoutException:
            log.warning("gemini (model %s) didn't answer in %ss", model, TIMEOUT)
            self.busy_until[model] = time.monotonic() + BUSY_FOR
            raise TryNext(SLOW, "timeout")
        except httpx.TransportError as e:
            log.warning("model.network model=%s error=%s", model, type(e).__name__)
            raise TryNext(BROKEN, "network")

        if r.status_code in RETRY_STATUSES:
            daily, wait = retry_info(r)
            pause = max(BUSY_FOR, wait or 0)
            retry_after = r.headers.get("Retry-After", "").strip()
            if re.fullmatch(r"[0-9]{1,10}", retry_after):
                pause = max(pause, int(retry_after))
            now = time.monotonic()
            until = now + pause
            if r.status_code == 429:
                pair = (model, slot)
                self._key_until[pair] = max(until, self._key_until.get(pair, 0))
                log.warning("model.key_pause model=%s slot=%d status=429 seconds=%d daily_quota=%s",
                            model, slot + 1, pause, daily)
                # Only pause the model when every key is cooling down.
                until = min(self._key_until.get((model, i), 0) for i in range(len(self._keys)))
                if until <= now:
                    raise TryNext(TIRED, "429")
                self.quota_until[model] = until
                pause = math.ceil(until - now)
            self.busy_until[model] = max(until, self.busy_until.get(model, 0))
            log.warning("model.pause model=%s status=%s seconds=%d daily_quota=%s",
                        model, r.status_code, pause, daily)
            raise TryNext(TIRED, str(r.status_code))
        if r.status_code == 404:
            log.error("model.missing model=%s status=404", model)
            self.busy_until[model] = time.monotonic() + BUSY_FOR
            raise TryNext(BROKEN, "404")
        if r.status_code != 200:
            # 400 "User location is not supported" and the like: another model won't help
            log.error("model.failed model=%s status=%s", model, r.status_code)
            raise GoydikError(BROKEN)
        try:
            data = r.json()
        except ValueError:
            raise TryNext(BROKEN) from None
        if not isinstance(data, dict):
            raise TryNext(BROKEN)
        usage = data.get("usageMetadata")
        if isinstance(usage, dict):
            counts = {key: value for key, value in usage.items() if type(value) is int}
            log.info("model.tokens model=%s prompt=%s answer=%s thinking=%s total=%s", model,
                     counts.get("promptTokenCount"), counts.get("candidatesTokenCount"),
                     counts.get("thoughtsTokenCount"), counts.get("totalTokenCount"))
        return parse(data)


def parse_learning(data):
    items = json_reply(data).get("items")
    if not isinstance(items, list):
        raise TryNext(BROKEN)
    return items


def parse_summary(data):
    summary = json_reply(data).get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise TryNext(BROKEN)
    return summary.strip()[:1600]


def answer_parser(plan, gifs):
    """Only allow IDs offered in this turn. Never take Telegram file IDs from model output."""
    def parse(data):
        answer = json_reply(data)
        def string(key):
            value = answer.get(key)
            return value.strip() if isinstance(value, str) else ""

        def number(key):
            value = answer.get(key)
            return value if type(value) is int else 0

        intent = string("intent") or string("kind")
        if intent not in INTENTS or plan.intent in PROTECTED or plan.intent in {"gif", "sticker"}:
            intent = plan.intent
        if intent == "bait":
            return None
        if number("target_id") not in (0, plan.target_id):
            raise TryNext(BROKEN)
        action = string("action") or ("gif" if number("gif") else "reply")
        if intent in PROTECTED or action not in ACTIONS:
            action = "reply"
        if action == "silence":
            if plan.intent == "laugh":
                return None
            action = "reply"
        text = string("text")[:MAX_REPLY]
        if intent not in {"technical", "question"}:
            text = tidy(text)
        gif_id = number("gif_id") or number("gif")
        sticker_id = number("sticker_id")
        gif = gifs[gif_id - 1] if action == "gif" and 1 <= gif_id <= len(gifs) else None
        sticker = ""
        if action == "sticker" and 1 <= sticker_id <= len(plan.stickers):
            sticker = plan.stickers[sticker_id - 1]["id"]
        reaction = string("reaction") if action == "reaction" and string("reaction") in REACTIONS else ""
        if not (gif or sticker or reaction):
            action = "reply"
            if not text:
                raise TryNext(BROKEN)
        ids = answer.get("used_joke_ids")
        used = tuple(n for n in ids if type(n) is int and n in plan.joke_ids)[:1] if isinstance(ids, list) else ()
        candidate = allowed_candidate(plan, answer.get("memory_candidate"))
        lore_id = number("lore_id")
        return Reply(
            text=text, gif=gif, action=action, sticker=sticker, reaction=reaction, intent=intent,
            target_id=plan.target_id, used_joke_ids=used if intent not in PROTECTED else (),
            topic=string("topic")[:60], memory_candidate=candidate,
            idea=string("idea")[:90] if intent not in PROTECTED else "",
            lore_id=lore_id if lore_id in plan.lore and intent not in PROTECTED else 0,
        )
    return parse


def parse_about(data):
    about = str(json_reply(data).get("about") or "").strip().rstrip(".")
    if not about:
        raise TryNext(BROKEN)
    return about[:300]


def own_answers(lines):
    """Гойдик's last answers among the chat lines."""
    return [line.split(": ", 1)[1] for line in lines if line.startswith("Гойдик: ")][-RECENT_OWN:]


def request_body(system, content, schema, temperature):
    """`content`: the user's text, or a list of parts (text, a video...)."""
    parts = [{"text": content}] if isinstance(content, str) else content
    return {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": 4096,
            # JSON keeps the model's reasoning out of the chat: only the "text" field is sent
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "thinkingConfig": {"thinkingLevel": THINKING_LEVEL},
        },
        # Friendly swearing sometimes trips the default harassment filter
        "safetySettings": [{"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"}],
    }


def reply_text(data):
    if (data.get("promptFeedback") or {}).get("blockReason"):
        raise GoydikError(BLOCKED)
    candidates = data.get("candidates") or []
    if not candidates:
        raise GoydikError(BLOCKED)
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    # Thinking models may return their reasoning as parts marked "thought"
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        if cand.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
            raise GoydikError(BLOCKED)
        log.warning("empty answer, finishReason=%s", cand.get("finishReason"))
        raise TryNext(BROKEN)
    return text


def json_reply(data):
    text = reply_text(data)
    try:
        reply = json.loads(text)
    except json.JSONDecodeError:
        reply = None
    if not isinstance(reply, dict):
        log.warning("answer is not a JSON object")
        raise TryNext(BROKEN)
    return reply


def tidy(text):
    """Chat style the models sometimes forget: quotes around, a signature, a final period,
    a GIF's description copied into its caption."""
    text = re.sub(r"^\[гифка[^\]]*\]", "", text.strip()).strip()
    if text.endswith(".") and not text.endswith(".."):
        text = text[:-1]
    if len(text) > 1 and text[0] in "«\"" and text[-1] in "»\"":
        text = text[1:-1].strip()
    if text.lower().startswith("гойдик:"):
        text = text.split(":", 1)[1].strip()
    return text[:MAX_REPLY]


def retry_info(r):
    """Keep only quota type and retry timing. Error bodies may echo private input."""
    try:
        data = r.json()
    except ValueError:
        return False, None
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict) or not isinstance(err.get("details"), list):
        return False, None
    wait, daily = None, False
    for detail in err.get("details") or []:
        if not isinstance(detail, dict):
            continue
        kind = str(detail.get("@type", ""))
        if kind.endswith("RetryInfo"):
            try:
                delay = float(str(detail.get("retryDelay", "")).rstrip("s"))
                if math.isfinite(delay):
                    wait = delay
            except ValueError:
                pass
        if kind.endswith("QuotaFailure") and isinstance(detail.get("violations"), list):
            quotas = [str(v.get("quotaId", "")) for v in detail["violations"] if isinstance(v, dict)]
            daily = daily or any("PerDay" in q for q in quotas)
    if daily:
        # Daily free quota is over: no point asking this model again soon,
        # whatever retryDelay says
        wait = max(wait or 0, DAILY_QUOTA_PAUSE)
    return daily, wait
