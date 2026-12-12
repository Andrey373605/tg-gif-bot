"""Small, reversible adjustments from ratings on distinct delivered messages."""
import re
from dataclasses import dataclass, field

MIN_RATED = 3
FEEDBACK_LIMIT = 500


@dataclass(frozen=True)
class ReplyFeedback:
    kind: str
    score: int


# Match the entire reply. Quoted praise, questions, irony markers and longer
# comments are too ambiguous to infer a vote without more context.
_LAUGH = re.compile(r"(?:[ах]*х[ао]+х[ахо]*|[ah]*ha+h[ah]*|(?:ха[ -]+){1,5}ха|ору+|ржу+|угараю)")
_PHRASES = {
    "praise": {"разъебал", "разъеб", "хорош", "хорошо сказано", "гениально", "красава", "красавчик",
               "смешно", "очень смешно", "зашло", "в голос"},
    "agreement": {"жиза", "жизненно", "в точку", "прям в точку", "точно в точку"},
    "dislike": {"не смешно", "совсем не смешно", "несмешно", "вообще не смешно", "не зашло", "кринж", "кринжово"},
    "fatigue": {"задолбал", "надоело"},
    "repetition": {"повторяешься", "опять одно и то же", "ты повторяешься", "уже было"},
}


def reply_feedback(text: str) -> ReplyFeedback | None:
    if not text or len(text) > 100 or ".." in text:
        return None
    phrase = " ".join(text.casefold().replace("ё", "е").split()).strip(" !.,)")
    if re.fullmatch(r"[😂🤣]+", phrase):
        return ReplyFeedback("laugh", 1)
    phrase = phrase.strip("😂🤣 !,)")
    if _LAUGH.fullmatch(phrase) or (phrase and all(_LAUGH.fullmatch(part) for part in re.split("[ ,!]+", phrase))):
        return ReplyFeedback("laugh", 1)
    for kind, phrases in _PHRASES.items():
        if phrase in phrases:
            return ReplyFeedback(kind, 1 if kind in {"praise", "agreement"} else -1)
    return None


@dataclass
class Signal:
    rated: int = 0
    balance: int = 0

    def add(self, score):
        if score:
            self.rated += 1
            self.balance += 1 if score > 0 else -1

    def adjustment(self):
        if self.rated < MIN_RATED or abs(self.balance) < 2:
            return 0
        # Shrink small samples and preserve exploration of all tones.
        return self.balance / (self.rated + 3)


@dataclass
class Feedback:
    tones: dict = field(default_factory=dict)
    formats: dict = field(default_factory=dict)
    gifs: dict = field(default_factory=dict)

    def add(self, intent, action, tone, uid, score):
        if not score:
            return
        if uid:
            self.gifs.setdefault(uid, Signal()).add(score)
        if intent not in {"gif", "sticker"}:
            self.formats.setdefault((intent, action), Signal()).add(score)
            if tone and action == "reply":
                self.tones.setdefault((intent, tone), Signal()).add(score)

    def tone_weight(self, intent, tone):
        return 2 ** (2 * self.tones.get((intent, tone), Signal()).adjustment())

    def gif_score(self, uid):
        return self.gifs.get(uid, Signal()).adjustment()

    def gif_interval(self, intent, default):
        bias = self.formats.get((intent, "gif"), Signal()).adjustment()
        return default + (2 if bias <= -0.3 else -1 if bias >= 0.3 else 0)
