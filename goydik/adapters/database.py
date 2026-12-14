"""SQLite and Turso storage for jokes."""
import json
import logging
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import replace
from functools import lru_cache
from itertools import chain
from pathlib import Path
from threading import RLock

from goydik.adapters.state import install
from goydik.application.ports import StorageError
from goydik.domain.dialogue import topics, words
from goydik.domain.memory import DAY
from goydik.domain.jokes import (
    USERNAME, Identity, Profile, build_context, discussion_person, match_identity, match_name,
    name_key, profile_patterns, resolve, username_key, validate_alias, validate_body, validate_priority,
)

ROOT = Path(__file__).resolve().parents[2]
PEOPLE_FILE = ROOT / "people.txt"
DEFAULT_DB = ROOT / "goydik.sqlite3"
PAGE_SIZE = 10
log = logging.getLogger(__name__)
WRITE_SQL = re.compile(
    r"^\s*(?:WITH\b.*?\)\s*)?(INSERT(?: OR (?:IGNORE|REPLACE))? INTO|UPDATE|DELETE FROM)\s+(\w+)",
    re.I | re.S,
)


class WriteLog:
    """Keep only DML metadata. RETURNING counts may change when the caller drains the cursor."""

    def __init__(self, db):
        self.db = db
        self.writes = []
        self.statements = 0
        self.last = "open"

    def execute(self, sql, parameters=()):
        self.statements += 1
        self.last = sql.split(maxsplit=1)[0].upper()
        match = WRITE_SQL.match(sql)
        if not match:
            return self.db.execute(sql, parameters)
        verb, table = match.groups()
        action = verb.split()[0].upper()
        if "REPLACE" in verb.upper():
            action = "REPLACE"
        elif action == "INSERT" and "ON CONFLICT" in sql.upper():
            action = "UPSERT"
        self.writes.append((table, action, None))
        cursor = self.db.execute(sql, parameters)
        self.writes[-1] = (table, action, cursor)
        return cursor

    def summary(self):
        entries = []
        for table, action, cursor in self.writes:
            if table in {"delivery_input", "batch_input"}:
                # INSTEAD OF triggers always report zero direct row changes.
                entries.append(f"trigger={table}")
                continue
            count = None
            with suppress(Exception):
                count = getattr(cursor, "rowcount", None)
            rows = count if isinstance(count, int) and count >= 0 else "?"
            entries.append(f"{table}.{action}={rows}")
        return " ".join(entries)


class TursoError(sqlite3.OperationalError):
    """A Turso database operation failed."""
    reason = "unknown"


def turso_error(operation, error):
    # Driver messages may include URLs, credentials or bound data. Only log
    # a fixed error category, never the exception text supplied by libsql.
    message = str(error).casefold()
    labels = (
        ("timeout", ("timeout", "timed out", "deadline", "expired transaction")),
        ("busy", ("locked", "sqlite_busy", "database is busy")),
        ("transaction closed", ("no transaction", "transaction has ended", "transaction is closed")),
        ("auth", ("unauthorized", "forbidden", "invalid token", "token expired")),
        ("constraint", ("constraint",)),
        ("network", ("connection", "dns", "transport", "stream", "socket")),
    )
    reason = next((name for name, terms in labels if any(term in message for term in terms)), "unknown")
    failure = TursoError(f"Turso {operation} failed ({type(error).__name__}, {reason}).")
    failure.reason = reason
    failure.operation = operation
    return failure


def retry_transient(operation, run):
    """Only for idempotent operations, with a fresh connection on each attempt."""
    for attempt, delay in enumerate((0.25, 1.0, None), 1):
        try:
            result = run()
        except StorageError as error:
            reason = getattr(error.__cause__, "reason", None)
            if delay is None or reason not in {"busy", "network", "timeout", "transaction closed"}:
                raise
            log.warning("db.retry operation=%s reason=%s attempt=%s wait_ms=%s",
                        operation, reason, attempt, int(delay * 1000))
            time.sleep(delay)
        else:
            if attempt > 1:
                log.info("db.recovered operation=%s attempt=%s", operation, attempt)
            return result


class TursoConnection:
    def __init__(self, url, token):
        try:
            import libsql
        except ImportError:
            raise TursoError("Install the project's libsql dependency to use Turso.") from None
        try:
            self.db = libsql.connect(database=url, auth_token=token, isolation_level=None)
        except Exception as error:
            raise turso_error("connect", error) from None

    def execute(self, sql, parameters=()):
        try:
            return TursoCursor(self.db.execute(sql, tuple(parameters)))
        except Exception as error:
            operation = sql.split(maxsplit=1)[0].upper()
            raise turso_error(operation, error) from None

    def commit(self):
        try:
            self.db.commit()
        except Exception as error:
            raise turso_error("commit", error) from None

    def rollback(self):
        try:
            self.db.rollback()
        except Exception as error:
            raise turso_error("rollback", error) from None

    def close(self):
        try:
            self.db.close()
        except Exception as error:
            raise turso_error("close", error) from None


class TursoCursor:
    """Some driver errors surface only when the result is consumed."""

    def __init__(self, cursor):
        self.cursor = cursor

    def __getattr__(self, name):
        return getattr(self.cursor, name)

    def fetchone(self):
        try:
            return self.cursor.fetchone()
        except Exception as error:
            raise turso_error("fetch", error) from None

    def fetchall(self):
        try:
            return self.cursor.fetchall()
        except Exception as error:
            raise turso_error("fetch", error) from None


def named_rows(cursor):
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def named_row(cursor):
    return next(iter(named_rows(cursor)), None)


@lru_cache(maxsize=2048)
def decode_strings(raw: str) -> tuple[str, ...]:
    return tuple(json.loads(raw))


def profiles(cursor) -> list[Profile]:
    rows = named_rows(cursor)
    for row in rows:
        row["aliases"] = decode_strings(row["aliases"])
        row["seed_patterns"] = decode_strings(row["seed_patterns"])
    return rows


def profile_by_id(db, person_id):
    return next(iter(profiles(db.execute("SELECT * FROM people WHERE id = ?", (person_id,)))), None)


class JokeStore:
    def __init__(self, path, seed=PEOPLE_FILE, *, turso_url=None, turso_token=None):
        self.path = Path(path) if path is not None else None
        self.seed = seed
        self.turso_url = turso_url
        self.turso_token = turso_token
        self._writer = RLock()
        self._next_cleanup = 0

    @contextmanager
    def connection(self, *, write=False, atomic=False):
        audit = None
        changes = ""
        backend = "turso" if self.turso_url else "sqlite"
        started = time.monotonic()
        wait_ms = 0
        try:
            # Keep short remote writes from competing with our own open transactions.
            with self._writer if self.turso_url and (write or atomic) else nullcontext():
                wait_ms = round((time.monotonic() - started) * 1000)
                with self._connection(write=write) as db:
                    audit = WriteLog(db)
                    yield audit
                    changes = audit.summary()
        except BaseException as error:
            if (audit and audit.writes) or isinstance(error, sqlite3.Error):
                targets = " ".join(f"{t}.{a}" for t, a, _ in audit.writes) if audit else ""
                log.warning("%s backend=%s error=%s reason=%s stage=%s operations=%s ms=%d wait_ms=%d",
                            "db.write unconfirmed" if write or atomic or targets else "db.read failed",
                            backend, type(error).__name__, getattr(error, "reason", "unknown"),
                            getattr(error, "operation", audit.last if audit else "open"), targets or "-",
                            (time.monotonic() - started) * 1000, wait_ms)
            elif write and isinstance(error, ValueError):
                log.info("db.skip reason=validation_before_write")
            if isinstance(error, sqlite3.Error):
                raise StorageError("Database operation failed") from error
            raise
        ms = round((time.monotonic() - started) * 1000)
        if changes or ms >= 1000:
            log.info("%s backend=%s ms=%s wait_ms=%s statements=%s %s",
                     "db.write committed" if changes else "db.slow", backend, ms, wait_ms,
                     audit.statements, changes or audit.last)

    def log_counts(self):
        with self.connection() as db:
            tables = [name for name, in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"
            ).fetchall() if not name.startswith("sqlite_") and re.fullmatch(r"[a-zA-Z_]\w*", name)]
            if not tables:
                return
            query = " UNION ALL ".join(f'SELECT count(*) FROM "{table}"' for table in tables)
            counts = db.execute(query).fetchall()
        log.info("db.rows backend=%s %s", "turso" if self.turso_url else "sqlite",
                 " ".join(f"{name}={row[0]}" for name, row in zip(tables, counts)))

    @contextmanager
    def _connection(self, *, write):
        connection = (TursoConnection(self.turso_url, self.turso_token) if self.turso_url
                      else sqlite3.connect(self.path, timeout=5, isolation_level=None))
        with closing(connection) as db:
            if not write:
                yield db
                return
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                with suppress(sqlite3.Error):
                    db.rollback()
                raise

    def autocommit_returning(self, sql, parameters, *, foreign_keys=False):
        """One atomic DML statement. Drain RETURNING before closing the connection."""
        with self.connection(atomic=True) as db:
            if foreign_keys:
                db.execute("PRAGMA foreign_keys = ON")
            return db.execute(sql, parameters).fetchall()

    def idempotent_returning(self, operation, sql, parameters, *, foreign_keys=False):
        return retry_transient(operation, lambda: self.autocommit_returning(sql, parameters, foreign_keys=foreign_keys))

    def initialize(self):
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        retry_transient("initialize", self._initialize)
        self.cleanup(int(time.time()))

    def cleanup(self, now):
        """Expiry is best effort. A failed DELETE must never roll back a delivery or schema."""
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + 1800
        try:
            with self.connection(atomic=True) as db:
                db.execute("PRAGMA foreign_keys = ON")
                # Group votes remain available for adaptation and /forgetme.
                db.execute("DELETE FROM deliveries WHERE chat>=0 AND created<?", (now - 30 * DAY,))
                for table, field in (("model_attempts", "created"), ("media_cache", "updated")):
                    db.execute(f"DELETE FROM {table} WHERE {field}<?", (now - 30 * DAY,))
                db.execute("DELETE FROM memories WHERE expires>0 AND expires<=?", (now,))
        except StorageError:
            self._next_cleanup = now + 60
            log.warning("db.cleanup deferred retry_after_s=60")

    def _initialize(self):
        query = "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name IN ('people', 'jokes')"
        with self.connection(write=True) as db:
            if db.execute(query).fetchone()[0] == 2:
                install(db)
                return
            db.execute("""
                CREATE TABLE people (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    username TEXT UNIQUE,
                    telegram_id INTEGER UNIQUE,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    seed_patterns TEXT NOT NULL DEFAULT '[]'
                )
            """)
            db.execute("""
                CREATE TABLE jokes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    person_id INTEGER REFERENCES people(id),
                    body TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 5)
                )
            """)
            db.execute("CREATE INDEX jokes_by_person ON jokes(person_id, priority DESC, id DESC)")
            install(db)
            if self.seed is not None:
                self.import_people(db)
            if self.path is not None:
                db.execute("PRAGMA user_version = 1")

    def import_people(self, db):
        profiles = []
        jokes_by_name = {}
        for block in re.split(r"^## ", self.seed.read_text(encoding="utf-8"), flags=re.M)[1:]:
            header, _, body = block.partition("\n")
            name, _, patterns = header.partition(":")
            patterns = patterns.split()
            username = patterns.pop().lower() if patterns and USERNAME.fullmatch(patterns[-1]) else None
            name = name.strip()
            profiles.append((name, username, json.dumps(patterns, ensure_ascii=False)))
            jokes_by_name[name] = [
                line.strip().removeprefix("- ") for line in body.splitlines() if line.strip().startswith("- ")
            ]
        if not profiles:
            return
        placeholders = ", ".join(["(?, ?, ?)"] * len(profiles))
        people = db.execute(
            f"INSERT INTO people(name, username, seed_patterns) VALUES {placeholders} RETURNING id, name",
            tuple(chain.from_iterable(profiles)),
        ).fetchall()
        # At equal priority the original first lines remain first.
        jokes = [(person_id, joke) for person_id, name in people for joke in reversed(jokes_by_name[name])]
        for start in range(0, len(jokes), 400):
            batch = jokes[start:start + 400]
            placeholders = ", ".join(["(?, ?)"] * len(batch))
            db.execute(f"INSERT INTO jokes(person_id, body) VALUES {placeholders}", tuple(chain.from_iterable(batch)))

    @staticmethod
    def candidates(db, identity):
        return profiles(db.execute(
            "SELECT * FROM people WHERE telegram_id = ? OR username = ?",
            (identity.telegram_id, username_key(identity.username)),
        ))

    def context(self, text, mentions=(), reply=None, sender=None):
        return self.context_details(text, mentions, reply, sender).text

    def context_details(self, text, mentions=(), reply=None, sender=None, *, chat_id=None, subject="", gif_context=""):
        with self.connection() as db:
            people = self.candidates(db, mentions[0]) if mentions else profiles(db.execute("SELECT * FROM people"))
            identity, person = resolve(people, text, mentions, reply, sender)
            person_id = person["id"] if person else None
            if chat_id is None:
                personal, common = self.topics(db, person_id)
                return build_context(identity, person, personal, common)
            rows = db.execute("""
                SELECT j.id,j.person_id,j.body,j.priority,coalesce(s.usage_count,0),
                       coalesce(s.positive_reactions-s.negative_reactions,0)
                FROM jokes j LEFT JOIN joke_stats s ON s.chat=? AND s.joke=j.id
                WHERE (j.person_id=? OR j.person_id IS NULL)
                  AND (s.last_used_at IS NULL OR s.last_used_at+s.cooldown<=?)
                ORDER BY j.priority DESC,j.id DESC LIMIT 100
            """, (chat_id, person_id, int(time.time()))).fetchall()
        target = (identity.telegram_id if identity else None) or (person["telegram_id"] if person else None)
        requested = f"{text} {subject}"
        discussion, keywords = topics(requested), words(requested)
        candidates = []
        for number, owner, body, priority, count, score in rows:
            tags = topics(body)
            hits = len(keywords & words(body))
            if tags and not (discussion & tags or hits):
                continue
            rank = priority + 4 * len(discussion & tags) + hits + max(-2, min(score, 2)) - min(3, count / 3)
            candidates.append((rank, number, owner, body, priority, ",".join(sorted(tags))))
        personal, common, selected = [], [], []
        for _, number, owner, body, priority, tags in sorted(candidates, reverse=True):
            group = personal if owner else common
            if len(group) < (4 if owner else 3):
                group.append(f"- #{number} [{priority}/5] {body}")
                selected.append((number, tags))
        context = build_context(identity, person, personal, common)
        # A previous subject can guide a GIF without changing whose facts and style we load.
        named = person if mentions or (identity is not reply and identity is not sender) else None
        if not named and gif_context and not mentions:
            named = discussion_person(people, gif_context)
        return replace(context, target_id=target or 0, joke_ids=tuple(n for n, _ in selected), tags=tuple(selected),
                       person_patterns=profile_patterns(named)[1] if named else ())

    @staticmethod
    def topics(db, person_id):
        # Bound each index scan separately, then sort at most 20 rows in one round trip.
        rows = db.execute("""
            SELECT * FROM (
                SELECT person_id, body, priority, id FROM jokes WHERE person_id = ?
                ORDER BY priority DESC, id DESC LIMIT 12
            )
            UNION ALL
            SELECT * FROM (
                SELECT person_id, body, priority, id FROM jokes WHERE person_id IS NULL
                ORDER BY priority DESC, id DESC LIMIT 8
            )
            ORDER BY priority DESC, id DESC
        """, (person_id,)).fetchall()
        personal, common = [], []
        for owner, body, priority, _ in rows:
            target = common if owner is None else personal
            target.append(f"- [{priority}/5] {body}")
        return personal, common

    def admin_person(self, db, target, *, create=False):
        if isinstance(target, int):
            person = profile_by_id(db, target)
            if person is None:
                raise ValueError("Такого человека пока нет в базе.")
            return person
        if isinstance(target, str):
            username = username_key(target)
            if target.startswith("@") and USERNAME.fullmatch(username):
                target = Identity(target, username)
            else:
                person = match_name(profiles(db.execute("SELECT * FROM people")), target, exact=True)
                if person is None:
                    raise ValueError("Такого имени нет в базе. Укажи @ник или ответь на сообщение человека.")
                return person
        person = match_identity(self.candidates(db, target), target)
        if not create:
            if person is None:
                raise ValueError("Такого человека пока нет в базе.")
            return person
        username = username_key(target.username)
        if target.telegram_id is not None and username:
            person_id = person["id"] if person else None
            db.execute(
                "UPDATE people SET username = NULL WHERE username = ? AND id IS NOT ?",
                (username, person_id),
            )
        if person is None:
            person_id = db.execute(
                "INSERT INTO people(name, username, telegram_id) VALUES (?, ?, ?) RETURNING id",
                (target.name, username, target.telegram_id),
            ).fetchone()[0]
        else:
            person_id = person["id"]
            if target.telegram_id is not None:
                db.execute(
                    "UPDATE people SET name = ?, username = ?, telegram_id = ? WHERE id = ?",
                    (target.name if person["name"].startswith("@") else person["name"], username, target.telegram_id, person_id),
                )
        return profile_by_id(db, person_id)

    def get_person(self, person_id):
        with self.connection() as db:
            return self.admin_person(db, person_id)

    def list_people(self, *, page=1):
        with self.connection() as db:
            rows = named_rows(db.execute(
                "SELECT id, name, username FROM people ORDER BY name COLLATE NOCASE, id LIMIT ? OFFSET ?",
                (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
            ))
        return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE

    def add(self, target, body):
        body = validate_body(body)
        with self.connection(write=True) as db:
            person = self.admin_person(db, target, create=True) if target else None
            joke_id = db.execute(
                "INSERT INTO jokes(person_id, body) VALUES (?, ?) RETURNING id",
                (person["id"] if person else None, body),
            ).fetchone()[0]
        return joke_id

    def add_alias(self, target, alias):
        alias = validate_alias(alias)
        with self.connection(write=True) as db:
            person = self.admin_person(db, target, create=True)
            aliases = person["aliases"]
            if name_key(alias) not in {name_key(value) for value in [person["name"], *aliases]}:
                db.execute("UPDATE people SET aliases = ? WHERE id = ?", (json.dumps([*aliases, alias]), person["id"]))

    def list(self, target=None, *, common=False, page=1):
        query = """
            SELECT jokes.id, jokes.body, jokes.priority, people.name, people.username
            FROM jokes LEFT JOIN people ON people.id = jokes.person_id
        """
        params = []
        with self.connection() as db:
            if common or target is not None:
                person = self.admin_person(db, target) if target else None
                query += " WHERE person_id IS ?"
                params.append(person["id"] if person else None)
            query += " ORDER BY priority DESC, jokes.id DESC LIMIT ? OFFSET ?"
            rows = named_rows(db.execute(query, [*params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE]))
        return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE

    def get(self, joke_id):
        with self.connection() as db:
            return named_row(db.execute("""
                SELECT jokes.id, jokes.body, jokes.priority, people.name, people.username
                FROM jokes LEFT JOIN people ON people.id = jokes.person_id WHERE jokes.id = ?
            """, (joke_id,)))

    def edit(self, joke_id, body):
        with self.connection(write=True) as db:
            return bool(db.execute(
                "UPDATE jokes SET body = ? WHERE id = ? RETURNING id", (validate_body(body), joke_id),
            ).fetchall())

    def set_priority(self, joke_id, priority):
        validate_priority(priority)
        with self.connection(write=True) as db:
            return bool(db.execute(
                "UPDATE jokes SET priority = ? WHERE id = ? RETURNING id", (priority, joke_id),
            ).fetchall())

    def delete(self, joke_id):
        with self.connection(write=True) as db:
            return bool(db.execute("DELETE FROM jokes WHERE id = ? RETURNING id", (joke_id,)).fetchall())
