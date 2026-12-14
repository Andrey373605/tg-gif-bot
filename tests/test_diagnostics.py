import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from goydik.adapters.analytics import AnalyticsStore
from goydik.adapters.database import JokeStore
from goydik.adapters.gemini import Gemini, PRIMARY_MODEL
from goydik.adapters.outbox import QueuedState
from goydik.adapters.state import StateStore
from goydik.adapters.training import TrainingStore
from goydik.application.consolidation import BATCH_SIZE, MAX_BATCH_SIZE, MIN_AGE_SECONDS, Consolidator
from goydik.application.ports import GoydikError, StorageError
from goydik.domain.feedback import reply_feedback
from goydik.domain.routing import Attempt
from goydik.domain.training import Example, matching_notes


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.db = JokeStore(self.path, seed=None)
        self.db.initialize()
        self.now = int(time.time())
        self.state = StateStore(self.db, lambda: self.now)
        self.archive = TrainingStore(self.db, lambda: self.now)
        self.reports = AnalyticsStore(self.db, lambda: self.now)

    def send(self, mid, chat=-1):
        self.state.record(chat, mid, None, 0, "", "", example=Example(5, "private question", "answer"))

    def queued(self):
        state = QueuedState(self.db, self.path.with_name("pending.sqlite3"), self.reports, lambda: self.now)
        state.initialize_queue()
        return state

    def test_outage_restart_replay_order_and_forget(self):
        self.state = self.queued()
        original_time = self.now
        with patch.object(self.state, "idempotent_returning", side_effect=StorageError()), \
                self.assertLogs("goydik.adapters", level="WARNING") as logs:
            self.send(1)
            self.state.vote(-1, 1, 6, 1, emojis={"👍"}, seq=1)
            self.state.record_reply_feedback(-1, 1, 7, 2, reply_feedback("кринж"), self.now, 2)
            self.state.save_attempts([Attempt("once", self.now, "reply", "test", 15, "ok", False, False)])
            self.assertEqual(self.state.pending_count(), 4)
            with self.assertRaises(StorageError):
                self.state.forget(-1, 5)
        self.assertNotIn("private question", " ".join(logs.output))
        self.now += 600
        restarted = self.queued()
        restarted.drain()
        self.assertEqual(restarted.pending_count(), 0)
        row, = self.archive.rows()
        self.assertEqual((row["created"], row["positive"], row["negative"]), (original_time, 1, 1))
        self.assertEqual(len(self.reports.recent_attempts()), 1)
        self.assertTrue(self.archive.finish_batch(-1, [row["id"]], []))
        restarted.vote(-1, 1, 6, -1, emojis={"👎"}, seq=3)
        self.assertEqual(next(self.archive.rows())["negative"], 2)
        restarted.forget(-1, 5)
        self.queued().drain()
        self.assertFalse(list(self.archive.rows()))

    def test_unconfirmed_write_replays_without_double_increment(self):
        state = self.queued()
        joke = self.db.add(None, "hello")
        real = state.idempotent_returning

        def lose_response(*args, **kwargs):
            real(*args, **kwargs)
            raise StorageError()

        with patch.object(state, "idempotent_returning", lose_response), self.assertLogs("goydik", "WARNING"):
            state.record(-1, 1, joke, 0, "", "", example=Example(1, "question", "answer"))
        self.queued().drain()
        self.assertEqual(len(list(self.archive.rows())), 1)
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT usage_count FROM joke_stats").fetchall(), [(1,)])

    async def test_worker_starts_immediately_drains_backlog_and_wakes_on_new_examples(self):
        for mid in range(MAX_BATCH_SIZE + BATCH_SIZE + 3):
            self.send(mid + 1)
        sizes = []
        done = asyncio.Event()

        async def analyze(turns):
            sizes.append(len(turns))
            return []

        model = AsyncMock()
        model.consolidate.side_effect = analyze
        worker = Consolidator(self.archive, model)
        original = worker.once

        async def run_one():
            saved = await original()
            if not saved:
                done.set()
            return saved

        worker.once = run_one
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(done.wait(), 4)
            self.assertEqual(sizes, [MAX_BATCH_SIZE, BATCH_SIZE + 3])
            done.clear()
            for mid in range(BATCH_SIZE):
                self.send(500 + mid)
            worker.wake.set()
            await asyncio.wait_for(done.wait(), 4)
            self.assertEqual(sizes, [MAX_BATCH_SIZE, BATCH_SIZE + 3, BATCH_SIZE])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def test_distinct_batches_reinforce_relevant_notes_in_same_group(self):
        known = dict(kind="context", keywords="чайник", note="Повторное наблюдение")
        newer = dict(kind="context", keywords="чайник", note="Свежая версия")
        for mid, items in enumerate(([known], [known], [newer, newer]), 1):
            self.send(mid)
            self.assertTrue(self.archive.finish_batch(-1, [mid], items))
        notes = self.state.recall(-1, 5).learned
        self.assertEqual(matching_notes(notes, "чайник", humor=True), [known["note"], newer["note"]])
        self.assertFalse(matching_notes(notes, "футбол", humor=True))
        self.assertFalse(self.state.recall(-2, 5).learned)

    def test_late_feedback_in_next_batch_is_aggregate_and_group_local(self):
        for mid in range(1, 4):
            self.state.record(-1, mid, None, 0, "", "", example=Example(4, "past content", "past answer"))
        self.assertTrue(self.archive.finish_batch(-1, [1, 2, 3], []))
        for mid in range(1, 4):
            self.state.vote(-1, mid, 5, 1)
        self.send(4)
        self.send(5)
        turns = self.archive.pending_batch(2, 0)[2]
        self.assertEqual(turns[0]["prior"], {"approved": 3, "disapproved": 0})
        self.assertNotIn("prior", turns[1])
        self.assertNotIn("past", str(turns))
        self.state.vote(-1, 1, 5, -1, seq=1)
        self.assertEqual(self.archive.pending_batch(2, 0)[2][0]["prior"], {"approved": 2, "disapproved": 1})
        self.assertTrue(self.archive.finish_batch(-1, [4, 5], []))
        self.send(6, chat=-2)
        self.assertNotIn("prior", self.archive.pending_batch(1, 0)[2][0])

    def test_delivery_recovers_from_busy_and_lost_ack_without_double_counting(self):
        joke = self.db.add(None, "hello")
        meme = self.state.add_meme(-1, "test", "example", "when", "avoid")
        calls = []

        class Remote(sqlite3.Connection):
            def execute(self, sql, params=()):
                calls.append(sql.strip().split()[0])
                if len(calls) == 1:
                    raise ValueError("database is locked private driver data")
                cursor = super().execute(sql, params)
                if len(calls) == 2:
                    cursor.fetchall()
                    raise ValueError("connection lost private driver data")
                return cursor

        driver = Mock()
        driver.connect.side_effect = lambda **kwargs: Remote(self.path, isolation_level=None)
        with patch.dict("sys.modules", libsql=driver), patch("goydik.adapters.database.time.sleep"), \
                self.assertLogs("goydik.adapters", level="INFO") as logs:
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="private token")
            remote._next_cleanup = self.now + 1800
            StateStore(remote).record(-1, 1, joke, meme, "", "", example=Example(5, "private prompt", "secret"))
        self.assertEqual(calls, ["INSERT"] * 3)
        output = " ".join(logs.output)
        self.assertNotIn("private", output)
        self.assertNotIn("secret", output)
        self.assertIn("reason=busy", output)
        self.assertIn("reason=network", output)
        self.assertIn("db.recovered", output)
        self.assertEqual(len(list(self.archive.rows())), 1)
        self.assertEqual(self.state.memes(-1)[0].popularity, 1)
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT usage_count FROM joke_stats").fetchall(), [(1,)])

    def test_expiry_failure_does_not_prevent_startup_or_new_examples(self):
        class Remote(sqlite3.Connection):
            def execute(self, sql, params=()):
                if sql.startswith("DELETE FROM deliveries"):
                    raise ValueError("database is locked")
                return super().execute(sql, params)

        driver = Mock()
        driver.connect.side_effect = lambda **kwargs: Remote(self.path, isolation_level=None)
        with patch.dict("sys.modules", libsql=driver), self.assertLogs("goydik.adapters", level="WARNING") as logs:
            remote = JokeStore(None, seed=None, turso_url="libsql://mock", turso_token="token")
            remote.initialize()
            state = StateStore(remote)
            state.record(-1, 1, None, 0, "", "", example=Example(5, "question", "answer"))
            state.cache(-1, "photo", "uid", "file", "caption")
        self.assertIn("db.cleanup deferred", " ".join(logs.output))
        self.assertEqual(len(list(self.archive.rows())), 1)
        self.assertEqual(self.state.cached(-1, "photo", "uid")[:2], ("file", "caption"))

    def test_failed_trigger_rolls_back_whole_delivery(self):
        with self.db.connection(write=True) as db:
            db.execute("""CREATE TRIGGER fail_example BEFORE INSERT ON learning_examples
                          BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertLogs("goydik.adapters", level="WARNING"), self.assertRaises(StorageError):
            self.send(1)
        self.assertFalse(self.reports.overview(1).actions)
        self.assertFalse(list(self.archive.rows()))

    async def test_queue_is_per_group_and_empty_batch_has_a_receipt(self):
        for mid in range(1, BATCH_SIZE):
            self.send(mid)
        for mid in range(1, 9):
            self.send(mid, chat=-2)
        self.state.vote(-1, 1, 7, 1)
        self.state.record_reply_feedback(-1, 2, 8, 3, reply_feedback("кринж"), self.now, 1)
        queue = self.reports.queue_stats(BATCH_SIZE, MIN_AGE_SECONDS)
        self.assertEqual((queue.total, queue.mature, queue.max_mature, queue.ready_groups, queue.rated),
                         (23, 23, 15, 0, 2))
        model = AsyncMock()
        model.consolidate.return_value = []
        worker = Consolidator(self.archive, model)
        self.assertFalse(await worker.once())
        model.consolidate.assert_not_awaited()
        self.send(BATCH_SIZE)
        self.assertEqual(self.reports.queue_stats(BATCH_SIZE, MIN_AGE_SECONDS).ready_groups, 1)
        with self.assertLogs("goydik", level="INFO") as logs:
            self.assertTrue(await worker.once())
        self.assertNotIn("private question", " ".join(logs.output))
        self.assertIn("status=empty", " ".join(logs.output))
        queue = self.reports.queue_stats(BATCH_SIZE, MIN_AGE_SECONDS)
        self.assertEqual(queue.archived, BATCH_SIZE)
        self.assertEqual((queue.total, queue.batches, queue.empty, queue.last_notes), (8, 1, 1, 0))
        with self.db.connection() as db:
            stats = json.loads(db.execute("SELECT stats FROM learned_batches").fetchone()[0])
            self.assertEqual((stats["positive"], stats["negative"]), (1, 1))
            self.assertEqual(db.execute("SELECT count(*) FROM learning_reactions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT sum(emoji_votes),sum(text_votes),sum(balance) FROM learning_feedback")
                             .fetchone(), (1, 1, 0))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_empty_batches_do_not_evict_notes_or_reprocess_sources(self):
        self.send(1)
        note = {"kind": "context", "keywords": "test", "note": "prior"}
        self.assertTrue(self.archive.finish_batch(-1, [1], [note]))
        self.assertFalse(self.archive.finish_batch(-1, [1], [note]))
        for mid in range(2, 16):
            self.send(mid)
            self.assertTrue(self.archive.finish_batch(-1, [mid], []))
        self.db.initialize()
        self.assertEqual(self.reports.queue_stats(BATCH_SIZE, MIN_AGE_SECONDS).empty, 14)
        self.assertEqual(self.state.recall(-1, 5).learned, [note])

    def test_vote_arriving_as_batch_finishes_still_counts_for_live_delivery(self):
        self.send(1)
        connect = self.state.connection

        def finish_before_write(*, write=False):
            if write:
                self.assertTrue(self.archive.finish_batch(-1, [1], []))
            return connect(write=write)

        with patch.object(self.state, "connection", finish_before_write):
            self.assertTrue(self.state.vote(-1, 1, 7, 1))
        self.assertEqual(self.reports.reaction_stats(-1), (1, 1, 0, 0))

    async def test_daily_quota_excludes_model_even_when_reserves_fail(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            if PRIMARY_MODEL in calls[-1]:
                details = [{"@type": "QuotaFailure", "violations": [{"quotaId": "RequestsPerDay"}]},
                           {"@type": "RetryInfo", "retryDelay": "52056s"}]
                return httpx.Response(429, json={"error": {"message": "sensitive input", "details": details}})
            return httpx.Response(503, text="sensitive input")

        model = Gemini("test", fallbacks="reserve", transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(model.close)
        with self.assertLogs("goydik", level="INFO") as logs:
            for _ in range(2):
                with self.assertRaises(GoydikError):
                    await model.ask("user", "private question")
        self.assertEqual(sum(PRIMARY_MODEL in call for call in calls), 1)
        self.assertNotIn("sensitive input", " ".join(logs.output))
        self.assertNotIn("private question", " ".join(logs.output))
        self.assertNotIn(PRIMARY_MODEL, model.model_order("reply"))
        model.quota_until[PRIMARY_MODEL] = time.monotonic() - 1
        self.assertIn(PRIMARY_MODEL, model.model_order("reply"))
