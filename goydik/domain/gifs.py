"""Keep GIFs described on request in memory so Гойдик can reuse them in replies."""

import re
from functools import lru_cache

from goydik.domain.jokes import instrumental, name_key

PER_CHAT = 150  # GIFs kept per chat, the oldest go first
IN_PROMPT = 12  # rank the full collection locally before sending descriptions
MAX_SIZE = 8 * 1024 * 1024  # bigger files aren't worth downloading for a description


class GifStore:
    def __init__(self):
        self.chats = {}  # str(chat_id) -> [{"id": file_id, "uid": file_unique_id, "about"}]

    def find(self, chat_id, uid):
        return next((g for g in self.chats.get(str(chat_id), []) if g["uid"] == uid), None)

    def remove(self, chat_id, uid):
        gifs = self.chats.get(str(chat_id), [])
        gifs[:] = [gif for gif in gifs if gif["uid"] != uid]

    def add(self, chat_id, file_id, uid, about, size=0, mime="video/mp4"):
        self.remove(chat_id, uid)
        gifs = self.chats.setdefault(str(chat_id), [])
        gifs.append({"id": file_id, "uid": uid, "about": about, "size": size, "mime": mime})
        del gifs[:-PER_CHAT]
        return gifs[-1]

    def choices(self, chat_id):
        return self.chats.get(str(chat_id), [])


# Terms shared between colloquial requests and descriptions generated from video.
# Use word boundaries so e.g. "кот" never matches "который".
_CONCEPTS = {
    "cat": r"кот(?:а|у|ом|е|ы|ов|ами|ик\w*|ят\w*|ен[ок]\w*)?|кошк\w*|кошеч\w*|котэ",
    "dog": r"пес|песик\w*|пс[ауы]|псом|собак\w*|собач\w*|щен\w*",
    "laugh": r"смех\w*|смешн\w*|сме[еюяй]\w*|рж[аеу]\w*|хохо[тч]\w*|угар\w*|ору|[ах]*хах[ах]*",
    "shock": r"шок\w*|удив\w*|офиг\w*|обалд\w*|ахуе\w*|охре\w*|неожидан\w*",
    "fear": r"испуг\w*|пуга\w*|стра[шх]\w*|ужас\w*|жутк\w*",
    "anger": r"зло[йстьмегую]\w*|зли[тш]\w*|бесит|бешен\w*|ярост\w*|гнев\w*|рейдж\w*|rage",
    "sad": r"плач\w*|плак\w*|рыда\w*|слез\w*|груст\w*|печал\w*",
    "celebrate": r"праздн\w*|поздрав\w*|радос\w*|раду\w*|ура+|побед\w*|выигра\w*",
    "applause": r"аплод\w*|хлопа\w*|браво|оваци\w*",
    "dance": r"танц\w*|пляш\w*|пляс\w*|флекс\w*|дискотек\w*",
    "confused": r"недоум\w*|непониман\w*|растеря\w*|непонят\w*",
    "tease": r"сарка[зс]\w*|ирони\w*|насмеш\w*|усмех\w*|закатыва\w*|ехид\w*",
    "approval": r"одобр\w*|соглас\w*|подмиг\w*|кива\w*",
    "tired": r"устал\w*|сонн\w*|засыпа\w*|спит|зева\w*|спать",
}
_CONCEPT = re.compile(r"\b(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in _CONCEPTS.items()) + r")\b")
_SKIP = set("""гиф гифка гифки гифку гифкой гифок гифочку gif gifs гойдик кинь скинь отправь пришли покажи дай
хочу можешь можно давай ответь плиз пожалуйста любую какую нибудь другую еще мне нам где про для как это
тут там так вот эта что чтобы который которая которые просто очень есть или какой какая тебе него она они
этот такой такую реакцию надпись надписью тему без под сам нормальную подходящую самую покажешь гифочка""".split())


def _features(text):
    text = text.casefold().replace("ё", "е")
    concepts = {match.lastgroup for match in _CONCEPT.finditer(text)}
    # Do not count the same word twice as a concept and an exact keyword.
    remaining = _CONCEPT.sub(" ", text)
    terms = {word[:5] for word in re.findall(r"[а-яa-z0-9]{3,}", remaining) if word not in _SKIP}
    return terms, concepts


@lru_cache(maxsize=1024)
def _description(about):
    terms, concepts = _features(about)
    # A name may be present only in a manually edited description.
    for token in re.findall(r"\b[А-ЯЁа-яё]{3,5}\b", about):
        word = name_key(token)
        if word in terms and (form := instrumental(word)):
            terms.add(form[:5])
    return terms, concepts


def shortlist(gifs, text, intent, history, feedback, person_patterns=()):
    """Return descriptions for Gemini and whether a local fallback is justified."""
    query = re.sub(r"^/(?:goydik|g)(?:@\w+)?\s+", "", text, flags=re.I)
    explicit = intent == "gif"
    personal = False
    if person_patterns and intent in {"gif", "banter", "laugh", "tease"}:
        normalized = name_key(query)
        named = next((p for p in person_patterns if p.search(normalized)), None)
        if named or not explicit:
            def depicts_person(gif):
                about = name_key(gif["about"])
                return any(pattern.search(about) for pattern in person_patterns)

            matches = [gif for gif in gifs if depicts_person(gif)]
            if matches:
                gifs = matches
                personal = True
                if named:
                    query = named.sub(" ", normalized)
    terms, concepts = _features(query)
    if intent in {"laugh", "tease", "celebrate"}:
        concepts.add(intent)
    if intent == "celebrate":
        concepts.add("applause")
    # Outside the resolved subject, history only breaks ties.
    context = " ".join(line.partition(": ")[2] for line in history[-2:] if "[гифка" not in line)
    prior_terms, prior_concepts = _features(context)

    def rank(gif):
        labels, cues = _description(gif["about"])
        direct = 3 * len(concepts & cues) + 2 * len(terms & labels)
        recent = len(prior_terms & labels) + len(prior_concepts & cues)
        return direct, recent, feedback.gif_score(gif["uid"])

    ranked = sorted(((rank(g), g) for g in gifs), key=lambda pair: pair[0], reverse=True)
    if not ranked:
        return [], False
    best, _, _ = ranked[0][0]
    complete = best == 3 * len(concepts) + 2 * len(terms)
    # A specific request with only partial hits needs a semantic decision from
    # Gemini. Never fall back to a dancing dog when asked for a dancing cat.
    if best:
        minimum = best if explicit and complete else 1
        ranked = [(score, gif) for score, gif in ranked if score[0] >= minimum]
    prefer = complete if explicit else personal or bool(best)
    return [gif for _, gif in ranked[:IN_PROMPT]], prefer
