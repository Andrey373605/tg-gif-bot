"""Joke topics in SQLite or Turso and deterministic Telegram recipient lookup."""
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from urllib.parse import urlsplit

PEOPLE_FILE = Path(__file__).with_name("people.txt")
DEFAULT_DB = Path(__file__).with_name("goydik.sqlite3")
USERNAME = re.compile(r"[a-z0-9_]{5,32}", re.I | re.ASCII)
MENTION = re.compile(r"(?<![\w@])@[a-z0-9_]{5,32}(?!\w)", re.I)
DEFAULT_PRIORITY = 3
MAX_JOKE_LENGTH = 500
PAGE_SIZE = 10


@dataclass(frozen=True)
class Identity:
    name: str
    username: str | None = None
    telegram_id: int | None = None


@dataclass(frozen=True)
class JokeContext:
    text: str
    person: str | None
    personal_count: int
    common_count: int


def username_key(username):
    return username.lstrip("@").lower() if username else None


def name_key(text):
    return " ".join(text.casefold().replace("ё", "е").split())


class TursoError(sqlite3.OperationalError):
    """A Turso database operation failed."""


class TursoConnection:
    def __init__(self, url, token):
        try:
            import libsql
        except ImportError:
            raise TursoError("Install the project's libsql dependency to use Turso.") from None
        try:
            self.db = libsql.connect(database=url, auth_token=token)
        except Exception as error:
            raise TursoError(f"Could not connect to Turso ({type(error).__name__}).") from None

    def execute(self, sql, parameters=()):
        try:
            return self.db.execute(sql, tuple(parameters))
        except Exception as error:
            raise TursoError(f"Turso query failed ({type(error).__name__}).") from None

    def close(self):
        self.db.close()


def named_rows(cursor):
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def named_row(cursor):
    return next(iter(named_rows(cursor)), None)


class JokeStore:
    def __init__(self, path, seed=PEOPLE_FILE, *, turso_url=None, turso_token=None):
        self.path = Path(path) if path is not None else None
        self.seed = seed
        self.turso_url = turso_url
        self.turso_token = turso_token

    @contextmanager
    def connection(self, *, write=False):
        connection = (TursoConnection(self.turso_url, self.turso_token) if self.turso_url
                      else sqlite3.connect(self.path, timeout=5, isolation_level=None))
        with closing(connection) as db:
            db.execute("PRAGMA foreign_keys = ON")
            if not write:
                yield db
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                with suppress(sqlite3.Error):
                    db.execute("ROLLBACK")
                raise

    def initialize(self):
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        query = "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name IN ('people', 'jokes')"
        with self.connection() as db:
            if db.execute(query).fetchone()[0] == 2:
                return
        with self.connection(write=True) as db:
            if db.execute(query).fetchone()[0] == 2:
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
            if self.seed is not None:
                self.import_people(db)
            if self.path is not None:
                db.execute("PRAGMA user_version = 1")

    def initialize_group_members(self):
        with self.connection() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS group_members (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    active INTEGER NOT NULL,
                    event_time INTEGER NOT NULL,
                    update_id INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, user_id)
                )
            """)

    def record_group_members(self, chat_id, members, event_time, update_id):
        with self.connection(write=True) as db:
            for user_id, name, active in members:
                db.execute("""
                    INSERT INTO group_members (chat_id, user_id, name, active, event_time, update_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (chat_id, user_id) DO UPDATE SET
                        name = excluded.name, active = excluded.active,
                        event_time = excluded.event_time, update_id = excluded.update_id
                    WHERE (excluded.event_time, excluded.update_id) >=
                          (group_members.event_time, group_members.update_id)
                """, (chat_id, user_id, name, int(active), event_time, update_id))

    def group_member_records(self, chat_id):
        with self.connection() as db:
            return db.execute("""
                SELECT user_id, name, active, event_time, update_id FROM group_members
                WHERE chat_id = ?
            """, (chat_id,)).fetchall()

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
    def by_identity(db, identity):
        if identity.telegram_id is not None:
            person = named_row(db.execute("SELECT * FROM people WHERE telegram_id = ?", (identity.telegram_id,)))
            if person is not None:
                return person
        if identity.username:
            return named_row(db.execute(
                "SELECT * FROM people WHERE username = ? AND (telegram_id IS NULL OR ? IS NULL OR telegram_id = ?)",
                (username_key(identity.username), identity.telegram_id, identity.telegram_id),
            ))
        return None

    @staticmethod
    def by_name(db, text, *, exact=False):
        normalized = name_key(MENTION.sub(" ", text))
        matches = []
        for person in named_rows(db.execute("SELECT * FROM people")):
            aliases = [person["name"], person["username"], *json.loads(person["aliases"])]
            for alias in aliases:
                if not alias:
                    continue
                key = name_key(alias)
                match = re.search(rf"(?<!\w){re.escape(key)}(?!\w)", normalized)
                if match and (not exact or match.group() == normalized):
                    matches.append((match.start(), -len(key), person["id"], person))
            if not exact:
                for pattern in json.loads(person["seed_patterns"]):
                    try:
                        match = re.search(rf"(?<!\w)(?:{pattern.replace('ё', 'е')})\w*", normalized)
                    except re.error:
                        # A database seeded by an older version can contain malformed patterns.
                        continue
                    if match:
                        matches.append((match.start(), -len(match.group()), person["id"], person))
        if matches:
            first = min(match[:2] for match in matches)
            people = {match[2]: match[3] for match in matches if match[:2] == first}
            if len(people) == 1:
                return next(iter(people.values()))
        return None

    def resolve(self, db, text, mentions, reply, sender):
        if mentions:
            identity = mentions[0]
            return identity, self.by_identity(db, identity)
        person = self.by_name(db, text)
        if person is not None:
            return Identity(person["name"], person["username"], person["telegram_id"]), person
        identity = reply or sender
        return identity, self.by_identity(db, identity) if identity else None

    def context(self, text, mentions=(), reply=None, sender=None):
        return self.context_details(text, mentions, reply, sender).text

    def context_details(self, text, mentions=(), reply=None, sender=None):
        with self.connection() as db:
            identity, person = self.resolve(db, text, mentions, reply, sender)
            sections = []
            label = None
            if identity:
                name = person["name"] if person else identity.name
                handle = f"@{identity.username}" if identity.username else None
                label = f"{name} ({handle})" if handle and username_key(name) != identity.username else name
                sections.append(f"Человек, к которому относится сообщение: {label}")
            personal = self.topics(db, person["id"], 12) if person else []
            if personal:
                sections.append("Приколы про этого человека:\n" + "\n".join(personal))
            common = self.topics(db, None, 8)
            if common:
                sections.append("Общие приколы чата:\n" + "\n".join(common))
        return JokeContext("\n\n".join(sections), label, len(personal), len(common))

    @staticmethod
    def topics(db, person_id, limit):
        rows = named_rows(db.execute(
            "SELECT body, priority FROM jokes WHERE person_id IS ? ORDER BY priority DESC, id DESC LIMIT ?",
            (person_id, limit),
        ))
        return [f"- [{row['priority']}/5] {row['body']}" for row in rows]

    def admin_person(self, db, target, *, create=False):
        if isinstance(target, int):
            person = named_row(db.execute("SELECT * FROM people WHERE id = ?", (target,)))
            if person is None:
                raise ValueError("Такого человека пока нет в базе.")
            return person
        if isinstance(target, str):
            username = username_key(target)
            if target.startswith("@") and USERNAME.fullmatch(username):
                target = Identity(target, username)
            else:
                person = self.by_name(db, target, exact=True)
                if person is None:
                    raise ValueError("Такого имени нет в базе. Укажи @ник или ответь на сообщение человека.")
                return person
        person = self.by_identity(db, target)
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
        return named_row(db.execute("SELECT * FROM people WHERE id = ?", (person_id,)))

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
        body = self.validate_body(body)
        with self.connection(write=True) as db:
            person = self.admin_person(db, target, create=True) if target else None
            joke_id = db.execute(
                "INSERT INTO jokes(person_id, body) VALUES (?, ?) RETURNING id",
                (person["id"] if person else None, body),
            ).fetchone()[0]
        return joke_id

    def add_alias(self, target, alias):
        alias = " ".join(alias.split())
        if not alias or len(alias) > 80:
            raise ValueError("Имя или кличка должны быть от 1 до 80 символов.")
        with self.connection(write=True) as db:
            person = self.admin_person(db, target, create=True)
            aliases = json.loads(person["aliases"])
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
                "UPDATE jokes SET body = ? WHERE id = ? RETURNING id", (self.validate_body(body), joke_id),
            ).fetchall())

    def set_priority(self, joke_id, priority):
        if not 1 <= priority <= 5:
            raise ValueError("Приоритет должен быть от 1 до 5.")
        with self.connection(write=True) as db:
            return bool(db.execute(
                "UPDATE jokes SET priority = ? WHERE id = ? RETURNING id", (priority, joke_id),
            ).fetchall())

    def delete(self, joke_id):
        with self.connection(write=True) as db:
            return bool(db.execute("DELETE FROM jokes WHERE id = ? RETURNING id", (joke_id,)).fetchall())

    @staticmethod
    def validate_body(body):
        body = body.strip()
        if not body or len(body) > MAX_JOKE_LENGTH:
            raise ValueError(f"Прикол должен быть от 1 до {MAX_JOKE_LENGTH} символов.")
        return body


def store_from_env():
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if url or token:
        if not url or not token:
            raise ValueError("Set both TURSO_DATABASE_URL and TURSO_AUTH_TOKEN to enable Turso.")
        address = urlsplit(url)
        if (address.scheme not in ("libsql", "https") or not address.hostname
                or address.username is not None or address.query or address.fragment
                or address.path not in ("", "/")):
            raise ValueError("TURSO_DATABASE_URL must be a libSQL database URL without embedded credentials.")
        return JokeStore(None, turso_url=url, turso_token=token)
    return JokeStore(os.environ.get("GOYDIK_DB_PATH") or DEFAULT_DB)
