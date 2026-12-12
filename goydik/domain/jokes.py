"""Identity matching and joke context rules."""
import re
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from typing import TypedDict

USERNAME = re.compile(r"[a-z0-9_]{5,32}", re.I | re.ASCII)
MENTION = re.compile(r"(?<![\w@])@[a-z0-9_]{5,32}(?!\w)", re.I)
DEFAULT_PRIORITY = 3
MAX_JOKE_LENGTH = 500


@dataclass(frozen=True)
class Identity:
    name: str
    username: str | None = None
    telegram_id: int | None = None


class Profile(TypedDict):
    id: int
    name: str
    username: str | None
    telegram_id: int | None
    aliases: tuple[str, ...]
    seed_patterns: tuple[str, ...]


@dataclass(frozen=True)
class JokeContext:
    text: str
    person: str | None
    personal_count: int
    common_count: int
    target_id: int = 0
    joke_ids: tuple[int, ...] = ()
    tags: tuple[tuple[int, str], ...] = ()
    person_patterns: tuple[re.Pattern, ...] = ()


def username_key(username):
    return username.lstrip("@").lower() if username else None


def name_key(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def instrumental(word):
    """Common Russian forms after «с». Never reduce a name to a bare prefix."""
    if not re.fullmatch(r"[а-я]{3,}", word):
        return None
    if word.endswith("я"):
        return word[:-1] + "ей"
    if word.endswith("а"):
        return word[:-1] + ("ей" if word[-2] in "жчшщц" else "ой")
    if word.endswith("й"):
        return word[:-1] + "ем"
    if word[-1] in "бвгджзклмнпрстфхцчшщ":
        return word + "ом"
    return None


@lru_cache(maxsize=2048)
def name_patterns(name, username, aliases, seed_patterns):
    """Cache only pure parsing work. A profile edit changes the cache key."""
    names = {name_key(value) for value in (name, username, *aliases) if value}
    # Some imported aliases are complete words (e.g. «староста»), others are regex stems.
    literal_seeds = [seed for seed in seed_patterns if seed.endswith(("а", "я"))]
    forms = {form for value in (name, *aliases, *literal_seeds) if value and (form := instrumental(name_key(value)))}
    patterns = [re.compile(rf"(?<!\w){re.escape(key)}(?!\w)") for key in names | forms]
    for pattern in seed_patterns:
        # Older seed files may contain malformed patterns.
        with suppress(re.error):
            patterns.append(re.compile(rf"(?<!\w)(?:{pattern.replace('ё', 'е')})\w*"))
    return frozenset(names), tuple(patterns)


def match_identity(people: list[Profile], identity: Identity) -> Profile | None:
    username = username_key(identity.username)
    by_username = None
    for person in people:
        if identity.telegram_id is not None and person["telegram_id"] == identity.telegram_id:
            return person
        if username and username == person["username"] and (
            identity.telegram_id is None or person["telegram_id"] is None
        ):
            by_username = person
    return by_username


def profile_patterns(person: Profile):
    return name_patterns(person["name"], person["username"], person["aliases"], person["seed_patterns"])


def match_name(people: list[Profile], text: str, *, exact=False) -> Profile | None:
    normalized = name_key(MENTION.sub(" ", text))
    matches = []
    for person in people:
        names, patterns = profile_patterns(person)
        if exact:
            if normalized in names:
                matches.append((0, -len(normalized), person["id"], person))
            continue
        for pattern in patterns:
            match = pattern.search(normalized)
            if match:
                matches.append((match.start(), -len(match.group()), person["id"], person))
    if matches:
        first = min(match[:2] for match in matches)
        winners = {match[2]: match[3] for match in matches if match[:2] == first}
        if len(winners) == 1:
            return next(iter(winners.values()))
    return None


def resolve(people, text, mentions, reply, sender):
    if mentions:
        identity = mentions[0]
        return identity, match_identity(people, identity)
    person = match_name(people, text)
    if person is not None:
        return Identity(person["name"], person["username"], person["telegram_id"]), person
    identity = reply or sender
    return identity, match_identity(people, identity) if identity else None


def discussion_person(people: list[Profile], text: str) -> Profile | None:
    """Earlier messages only have plain text, without Telegram mention entities."""
    mention = MENTION.search(text)
    if mention:
        handle = mention.group()
        return match_identity(people, Identity(handle, handle))
    return match_name(people, text)


def build_context(identity, person, personal, common):
    sections = []
    label = None
    if identity:
        name = person["name"] if person else identity.name
        handle = f"@{identity.username}" if identity.username else None
        label = f"{name} ({handle})" if handle and username_key(name) != identity.username else name
        sections.append(f"Человек, к которому относится сообщение: {label}")
    if personal:
        sections.append("Приколы про этого человека:\n" + "\n".join(personal))
    if common:
        sections.append("Общие приколы чата:\n" + "\n".join(common))
    return JokeContext("\n\n".join(sections), label, len(personal), len(common))


def validate_body(body):
    body = body.strip()
    if not body or len(body) > MAX_JOKE_LENGTH:
        raise ValueError(f"Прикол должен быть от 1 до {MAX_JOKE_LENGTH} символов.")
    return body


def validate_alias(alias):
    alias = " ".join(alias.split())
    if not alias or len(alias) > 80:
        raise ValueError("Имя или кличка должны быть от 1 до 80 символов.")
    return alias


def validate_priority(priority):
    if not 1 <= priority <= 5:
        raise ValueError("Приоритет должен быть от 1 до 5.")
