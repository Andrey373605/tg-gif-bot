"""Voluntary chat-local memories and shared vocabulary."""
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from goydik.domain.feedback import Feedback
from goydik.domain.dialogue import Style, topics, words

DAY = 86400
KINDS = {"событие": 14 * DAY, "обещание": 30 * DAY, "интерес": 0, "факт": 0, "состояние": 6 * 3600}
LOCAL = timezone(timedelta(hours=3))
SENSITIVE = re.compile(
    r"парол|секрет|токен|диагноз|болезн|болею|депрес|беремен|секс|интим|лечен|врач|больниц|"
    r"паспорт|карты|адрес|живет на|телефон|политик|религи|суицид|пин.код|https?://|@\w|(?:\d\D{0,3}){6}", re.I,
)


def short(text, limit=230):
    value = " ".join(text.split())
    if not value or len(value) > limit:
        raise ValueError(f"Нужно от 1 до {limit} символов.")
    return value


def infer_kind(text):
    if re.search(r"обещаю|точно сделаю|обязуюсь", text, re.I):
        return "обещание"
    if re.search(r"завтра|сегодня|вчера|собес|экзамен|поездка", text, re.I):
        return "событие"
    if re.search(r"увлекаюсь|люблю|интересуюсь", text, re.I):
        return "интерес"
    return "факт"


def change_style(style, key, value):
    fields = {"имя": "name", "темы": "interests", "юмор": "humor", "стоп": "avoid"}
    if key in fields:
        return replace(style, **{fields[key]: "" if value == "-" else short(value, 80)})
    if key == "подколы":
        level = re.fullmatch(r"(10|[0-9])(?:\s*/\s*10)?", value.strip())
        if not level:
            raise ValueError("Укажи целое число от 0 до 10. Например /style подколы 7 или /style подколы 7/10.")
        return replace(style, tease=int(level[1]))
    if key == "гифки" and value in {"нет", "редко", "обычно", "часто"}:
        return replace(style, gifs=value)
    if key == "память" and value in {"on", "off"}:
        return replace(style, suggestions=value == "on")
    raise ValueError("Проверь параметры в /style.")


@dataclass(frozen=True)
class Fact:
    id: int
    kind: str
    body: str
    created: int
    expires: int

    def render(self):
        day = datetime.fromtimestamp(self.created, LOCAL).strftime("%d.%m.%Y %H:%M")
        return f"{self.kind} от {day} — {self.body}"


@dataclass(frozen=True)
class Meme:
    id: int
    name: str
    meaning: str
    when: str
    avoid: str
    popularity: int
    last_used: int

    def render(self):
        return f"{self.name} — {self.meaning}. Уместно — {self.when}. Исключения — {self.avoid}"


@dataclass
class Recall:
    style: Style = field(default_factory=Style)
    facts: list[Fact] = field(default_factory=list)
    memes: list[Meme] = field(default_factory=list)
    fingerprints: set[str] = field(default_factory=set)
    feedback: Feedback = field(default_factory=Feedback)
    learned: list[dict] = field(default_factory=list)
    group_style: dict[str, str] = field(default_factory=dict)
    group_facts: list[tuple[str, str]] = field(default_factory=list)

    def shared_context(self, text):
        keys = words(text)
        ranked = []
        for key, meaning in self.group_facts:
            line = f"{key} — {meaning}"
            score = 3 * int(key in text.casefold()) + len(keys & words(line))
            if score and not self.style.blocked(line):
                ranked.append((score, line))
        return [line for _, line in sorted(ranked, key=lambda x: -x[0])[:3]]

    def shared_style(self):
        return {key: value for key, value in self.group_style.items()
                if not self.style.blocked(value) and (key == "tone" or not getattr(self.style, key, None))
                and (key != "humor" or self.style.tease)}

    def relevant(self, text):
        keys = words(text)
        themes = topics(text)
        general = re.search(r"помнишь|обо мне|про меня|мои планы|как дела|что нового|^привет\b", text, re.I)
        ranked = []
        for fact in self.facts:
            if self.style.blocked(fact.body):
                continue
            hits = len(keys & words(fact.body)) + len(themes & topics(fact.body))
            if hits or general or (fact.kind == "обещание" and "обещ" in text.lower()):
                ranked.append((hits, fact.created, fact.render()))
        return [line for _, _, line in sorted(ranked, reverse=True)[:5]]

    def vocabulary(self, text, now, *, explain=False):
        keys = words(text)
        ranked = []
        for m in self.memes:
            direct = m.name.casefold() in text.casefold()
            overlap = len(keys & words(m.name + " " + m.when + " " + m.meaning))
            if not direct and (explain or not overlap):
                continue
            if not explain and m.last_used and now - m.last_used <= DAY:
                continue
            if not (keys & words(m.avoid)) and not self.style.blocked(m.render()):
                ranked.append((direct, overlap, m))
        return {m.id: m.render() for _, _, m in sorted(ranked, key=lambda x: x[:2], reverse=True)[:3]}


def allowed_candidate(plan, candidate):
    if not isinstance(candidate, dict) or not all(
            isinstance(candidate.get(k), str) and candidate[k].strip() for k in ("kind", "body")):
        return None
    kind, body = candidate["kind"], candidate["body"]
    allowed = plan.suggest_lore if kind == "мем" else plan.suggest and kind in KINDS
    if allowed and not SENSITIVE.search(body) and not plan.style.blocked(body):
        return {"kind": kind, "body": body}
    return None
