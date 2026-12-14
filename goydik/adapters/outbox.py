"""Write-ahead queue for deliveries, reaction updates and model measurements."""
import json
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from threading import RLock

from goydik.adapters.state import StateStore
from goydik.application.ports import StorageError
from goydik.domain.feedback import ReplyFeedback
from goydik.domain.training import Example

log = logging.getLogger(__name__)


class QueuedState(StateStore):
    """Keep local writes short. Do not hold a SQLite transaction across a network call."""

    def __init__(self, database, path, reports, clock=time.time):
        super().__init__(database, clock)
        self.path = path
        self.reports = reports
        self._drain_lock = RLock()
        self._append_lock = RLock()

    @contextmanager
    def _local(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA secure_delete=ON")
                yield db
        except sqlite3.Error as error:
            log.error("outbox.local_failed error=%s", type(error).__name__)
            raise StorageError("Local queue unavailable") from error

    def initialize_queue(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._local() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                payload TEXT NOT NULL, created INTEGER NOT NULL)""")
        log.info("outbox.ready pending=%s", self.pending_count())

    def pending_count(self):
        with self._local() as db:
            return db.execute("SELECT count(*) FROM pending").fetchone()[0]

    def _apply(self, kind, payload):
        args, kwargs = json.loads(payload)
        if kind == "delivery":
            if kwargs.get("example"):
                kwargs["example"] = Example(**kwargs["example"])
            return super().record(*args, **kwargs)
        if kind == "vote":
            return super().vote(*args, **kwargs)
        if kind == "counts":
            return super().reaction_counts(*args)
        if kind == "reply":
            if args[4]:
                args[4] = ReplyFeedback(**args[4])
            return super().record_reply_feedback(*args)
        if kind == "metrics":
            return self.reports.save_attempts(args)
        raise StorageError("Unsupported queue entry")

    def drain(self, limit=32):
        with self._drain_lock:
            with self._local() as db:
                rows = db.execute("SELECT id,kind,payload,created FROM pending ORDER BY id LIMIT ?", (limit,)).fetchall()
            last, result = None, None
            for number, kind, payload, created in rows:
                try:
                    result = self._apply(kind, payload)
                except StorageError:
                    log.warning("outbox.deferred id=%s kind=%s age_s=%d", number, kind, self.clock() - created)
                    break
                # All targets are safe to replay if the process stops before this DELETE.
                with self._local() as db:
                    db.execute("DELETE FROM pending WHERE id=?", (number,))
                last = number
                log.info("outbox.confirmed id=%s kind=%s age_s=%d skipped=%s",
                         number, kind, self.clock() - created, result is False)
            return last, result

    def _submit(self, kind, args, kwargs=None):
        payload = json.dumps([args, kwargs or {}], ensure_ascii=False, separators=(",", ":"))
        with self._append_lock:
            try:
                with self._local() as db:
                    number = db.execute("INSERT INTO pending(kind,payload,created) VALUES(?,?,?)",
                                        (kind, payload, int(self.clock()))).lastrowid
                    first = db.execute("SELECT min(id) FROM pending").fetchone()[0]
            except StorageError:
                # If only the spool disk failed, the primary may still be healthy.
                log.error("outbox.direct_write kind=%s", kind)
                return self._apply(kind, payload)
        if number == first:
            with self._drain_lock:
                last, result = self.drain(limit=1)
                if last == number:
                    return result
        log.warning("outbox.queued kind=%s id=%s", kind, number)
        return False

    def record(self, chat, message, joke, meme, fingerprint, tags, **kwargs):
        example = kwargs.pop("example", None)
        if example and chat < 0 and message > 0 and kwargs.get("action", "reply") in {"reply", "gif", "sticker"}:
            kwargs["example"] = asdict(example)
        kwargs["created"] = int(self.clock())
        return self._submit("delivery", (chat, message, joke, meme, fingerprint, tags), kwargs)

    def vote(self, chat, message, actor, score, *, emojis=None, changed=None, seq=0):
        return self._submit("vote", (chat, message, actor, score),
                            dict(emojis=sorted(emojis) if emojis is not None else None,
                                 changed=changed or int(self.clock()), seq=seq))

    def reaction_counts(self, chat, message, counts, changed, seq):
        return self._submit("counts", (chat, message, counts, changed, seq))

    def record_reply_feedback(self, chat, message, actor, reply_id, feedback, changed, seq):
        return self._submit("reply", (chat, message, actor, reply_id, asdict(feedback) if feedback else None,
                                      changed, seq))

    def save_attempts(self, batch):
        self._submit("metrics", batch)

    def recent_attempts(self):
        return self.reports.recent_attempts()

    def forget(self, chat, owner, item=None, *, promise=False):
        if item is not None:
            return super().forget(chat, owner, item, promise=promise)
        # A previous queued write must never restore data after a confirmed erasure.
        with self._append_lock, self._drain_lock:
            self.drain()
            if self.pending_count():
                raise StorageError("Waiting for queued writes before erasure")
            return super().forget(chat, owner)
