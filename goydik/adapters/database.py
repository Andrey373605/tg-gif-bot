"""SQLite and Turso storage for jokes."""
import json
import re
import sqlite3
import time
from dataclasses import replace
from contextlib import closing, contextmanager, suppress
from functools import lru_cache
from itertools import chain
from pathlib import Path

from goydik.adapters.state import install
from goydik.application.ports import StorageError
from goydik.domain.dialogue import topics, words
from goydik.domain.jokes import (
    USERNAME, Identity, Profile, build_context, discussion_person, match_identity, match_name,
    name_key, profile_patterns, resolve, username_key, validate_alias, validate_body, validate_priority,
)

ROOT = Path(__file__).resolve().parents[2]
PEOPLE_FILE = ROOT / "people.txt"
DEFAULT_DB = ROOT / "goydik.sqlite3"
PAGE_SIZE = 10


class TursoError(sqlite3.OperationalError):
    """A Turso database operation failed."""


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
    return TursoError(f"Turso {operation} failed ({type(error).__name__}, {reason}).")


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
            return self.db.execute(sql, tuple(parameters))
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
        self.db.close()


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

    @contextmanager
    def connection(self, *, write=False):
        try:
            with self._connection(write=write) as db:
                yield db
        except sqlite3.Error as error:
            raise StorageError("Database operation failed") from error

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

    def autocommit_returning(self, sql, parameters):
        """One atomic DML statement. Drain RETURNING before closing the connection."""
        with self.connection() as db:
            cursor = db.execute(sql, parameters)
            try:
                return cursor.fetchall()
            except ValueError as error:
                raise turso_error("fetch", error) from None

    def initialize(self):
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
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
