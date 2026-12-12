"""Local intent and topic hints, personal boundaries and reaction selection."""
import re
from dataclasses import dataclass, field

from goydik.domain.feedback import Feedback

TOPICS = {
    "работа": r"работ|собес|офф?ер|увол|ваканс|резюме",
    "учёба": r"сесси|уч[её]б|лаб[ауые]|пары|пару|экзам|зач[её]т|диплом|защит",
    "код": r"докер|docker|python|код[аеу]?\b|компил|баг|сервер|nginx|депло|ошибк|кубер|sql|git\b",
    "игры": r"игр[ауые]|дот[ауе]|кс\b|steam|дискорд",
    "деньги": r"ден[ье]г|зарплат|рубл|бюджет|цен[ауые]|долг",
    "планы": r"собир|встреч|поезд|шашлык|во сколько|куда ид[её]м|обеща",
    "спорт": r"футбол|тренир|качалк|качаться|спорт",
    "отношения": r"отношени|девушк|парн[яе]|свидани",
    "музыка": r"концерт|музык|альбом|трек|гитар",
    "авто": r"машин|тачк|авто|права\b",
}
GIF_REQUEST = re.compile(
    r"(?:^|\b)(?:кинь|скинь|пришли|покажи|хочу|дай|давай|ответь|подбери|отправь|можно)"
    r".{0,45}?\b(?:гиф\w*|gif\w*)\b|^(?:гиф(?:ку|ка|кой|очка|очку)?|gif)(?:\s+плиз)?[!? .]*$", re.I,
)
PROTECTED = {"serious", "technical", "question", "support", "clarify"}
REACTIONS = ("👍", "❤️", "🔥", "😁", "🤔", "👏", "🤣", "😢", "🤯", "🤝", "🤡", "🗿")
INTENTS = ("banter", "technical", "question", "serious", "support", "celebrate", "clarify", "laugh",
           "tease", "story", "gif", "sticker", "bait")


def topics(text):
    return {key for key, pattern in TOPICS.items() if re.search(pattern, text, re.I)}


def words(text):
    return {word[:5] for word in re.findall(r"[а-яa-z0-9ё]{4,}", text.casefold().replace("ё", "е"))
            if word not in {"просто", "какой", "какая", "сейчас", "давай", "гойдик", "вообще", "опять", "очень"}}


def intent_for(text):
    text = re.sub(r"^/(?:goydik|g)(?:@\w+)?\s*", "", text.strip().lower())
    if re.search(r"мне (?:очень |реально )?(?:плохо|страшно|тяжело)|уволили|умер(?:ла)?\b|депрес|не хочу жить|расстались", text):
        return "serious"
    if re.search(r"при ч[её]м|прич[её]м|ты не понял|я не про|с чего ты взял|что ты имел в виду", text):
        return "clarify"
    if re.search(r"ответишь[ ,—-]+(?:значит )?(?:ты )?(?:лох|проиграл)|^не отвечай\b", text):
        return "bait"
    if re.search(r"\bты .{0,15}(?:бесполез|идиот|дурак|туп|еблан)|шутить умеешь", text):
        return "tease"
    if re.search(r"\b(?:без (?:гиф|gif|стикер)|только текст|не (?:кидай|присылай|надо|хочу|давай|отправляй).{0,16}(?:гиф|gif|стикер))", text):
        return "question"
    if re.search(r"(?:как|можно ли|хочу).{0,24}(?:сделать|создать|добавить|скачать|сохранить).{0,24}(?:гиф|gif)", text):
        return "question"
    if GIF_REQUEST.search(text):
        return "gif"
    if re.search(r"(?:кинь|покажи|дай|ответь|пришли|скинь).{0,25}стикер", text):
        return "sticker"
    if re.search(r"как (?:прош[её]л|дела|жизнь)|что нового", text):
        return "banter"
    if re.search(r"\b(?:помоги|почему|объясни|как\b|что такое|где\b|когда\b)|во сколько|кто ид[её]т|подскажи|не запускается|\?", text):
        return "technical" if "код" in topics(text) else "question"
    if re.search(r"наш[её]л работу|получил[аи]? офф?ер|(?:сдал|закрыл)[аи]? (?:сесси|экзам|лаб)|переезжаю|меня взяли", text):
        return "celebrate"
    if re.search(r"переживаю|боюсь|не успеваю|завтра (?:собес|экзам|защит)", text):
        return "support"
    if re.fullmatch(r"[\sахпзхahe😂🤣!]+|лол[! ]*", text) and (len(text) >= 3 or "😂" in text or "🤣" in text):
        return "laugh"
    if re.search(r"расскажи (?:байку|истори|что-нибудь)", text):
        return "story"
    return "banter"


@dataclass(frozen=True)
class Style:
    tease: int = 3
    interests: str = ""
    humor: str = ""
    avoid: str = ""
    name: str = ""
    gifs: str = "обычно"
    suggestions: bool = False

    def blocked(self, text):
        return any(term.strip().casefold() in text.casefold() for term in self.avoid.split(",") if term.strip())


@dataclass
class ReplyPlan:
    intent: str = "banter"
    target_id: int = 0
    style: Style = field(default_factory=Style)
    stickers: list[dict] = field(default_factory=list)
    joke_ids: tuple[int, ...] = ()
    memories: list[str] = field(default_factory=list)
    lore: dict[int, str] = field(default_factory=dict)
    previous: list[str] = field(default_factory=list)
    suggest: bool = False
    suggest_lore: bool = False
    group: bool = False
    prefer_gif: bool = False
    feedback: Feedback = field(default_factory=Feedback)
    learned: list[str] = field(default_factory=list)


def similar(first, second):
    a, b = words(first), words(second)
    return bool(a and b and (a == b or (len(a & b) >= 2 and len(a & b) / len(a | b) >= .6)))


def gif_rank(gif, text, intent):
    description = gif["about"].lower()
    cues = {"laugh": "смех|сме[её]т|рж[её]т|хохоч", "celebrate": "аплод|поздрав|празд|радост",
            "tease": "глаза|закатыва|сарказм|ирони", "banter": "удив|шок|растеря"}
    return 3 * len(words(description) & words(text)) + int(bool(re.search(cues.get(intent, r"(?!)"), description)))


def recurring_phrase(text, lines):
    """Offer the model a chance to explain a recurring group expression."""
    keys = words(text)
    occurrences = [words(line.partition(": ")[2]) for line in lines if not line.startswith("Гойдик:")]
    return any(sum(key in prior for prior in occurrences) >= 2 for key in keys)
