"""Per-chat memory and selection of GIFs for the next answer."""
import re
from collections import deque
from dataclasses import dataclass, field

from goydik.domain.dialogue import intent_for, topics, words
from goydik.domain.feedback import reply_feedback

MAX_INPUT = 2000
HISTORY_LIMIT = 20
RECENT_LIMIT = 30
RECENT_MAX_CHARS = 500
FRESH_LINES = 5  # GIFs posted in the last few messages aren't sent back


def continues_joke(text):
    phrase = re.sub(r"^/(?:goydik|g)(?:@\w+)?\s*", "", text.strip().lower())
    if not phrase or intent_for(phrase) == "laugh":
        return True
    vote = reply_feedback(phrase)
    if vote:
        return vote.score > 0
    if len(phrase.split()) > 8:
        return False
    if re.match(r"(?:(?:ну|а|и|вот|это|же|опять|про|у|с) +)*(?:он|она|него|неё|нее|ему|ей|его|её|ним|ней)\b", phrase):
        return True
    return bool(re.fullmatch(r"(?:ну |вот )?(?:опять|классика|да+|жесть|вот это да|хорош|лол)[!., 😂🤣]*", phrase))


def gif_subject(text):
    # Descriptions of incoming media aren't a new discussion about a person.
    text = re.sub(r"\[(?:гифка|фото)(?:: [^\]]*)?\]", "", text).strip()
    return text if intent_for(text) in {"banter", "laugh", "tease"} else ""


def fresh_gifs(choices, text, recent):
    """The group's GIFs Гойдик may answer with (they're collected in groups only), minus the
    ones just posted: a GIF sent to him would fit his answer best, and he'd send it right
    back. Only the last few messages and his own answers count: the whole log is 30 messages,
    and while the collection is young that's every GIF it has."""
    seen = "\n".join([text] + recent[-FRESH_LINES:] + [line for line in recent if line.startswith("Гойдик:")])
    return [g for g in choices if f"[гифка: {g['about']}]" not in seen]


def question_line(author, text, note):
    message = f"{author}: {text[:MAX_INPUT]}"
    return f"{message}\n({note})" if note else message


@dataclass
class Line:
    id: int
    who: str
    text: str
    topic: int | None = None
    parent: int | None = None
    user_id: int | None = None
    sticker: dict | None = None


@dataclass
class Conversation:
    recent: deque[Line] = field(default_factory=lambda: deque(maxlen=RECENT_LIMIT))
    private: list[str] = field(default_factory=list)

    ideas: dict[int | None, deque] = field(default_factory=dict)
    since_gif: dict[int | None, int] = field(default_factory=dict)

    def delivered(self, topic, gif, idea):
        self.remember_idea(topic, idea)
        if gif:
            self.since_gif[topic] = 0
        elif topic in self.since_gif:
            self.since_gif[topic] += 1
        if len(self.since_gif) > 40:
            self.since_gif.pop(next(iter(self.since_gif)))

    def remember(self, message_id, who, text, *, topic=None, parent=None, user_id=None, sticker=None, edited=False):
        entry = Line(message_id, who, text[:RECENT_MAX_CHARS], topic, parent, user_id, sticker)
        for i, current in enumerate(self.recent):
            if current.id == message_id:
                if text:
                    self.recent[i] = entry
                else:
                    self.recent.remove(current)
                return
        if not edited and text:
            self.recent.append(entry)

    def remember_idea(self, topic, idea):
        if idea:
            self.ideas.setdefault(topic, deque(maxlen=12)).append(idea)
            if len(self.ideas) > 40:
                self.ideas.pop(next(iter(self.ideas)))

    def stickers(self, topic, exclude_id):
        choices = {}
        for line in self.recent:
            if line.topic == topic and line.sticker and line.id != exclude_id:
                choices[line.sticker["id"]] = line.sticker
        return list(choices.values())[-10:]

    def forget(self, message_id):
        for line in list(self.recent):
            if line.id == message_id:
                self.recent.remove(line)

    def describe(self, message_id, kind, about):
        for line in self.recent:
            if line.id == message_id:
                line.text = line.text.replace(f"[{kind}]", f"[{kind}: {about}]", 1)

    def recent_subject(self, message_id, topic, parent=None):
        """Follow a short exchange back to its subject, never using author labels."""
        recent = sorted((line for line in self.recent if line.topic == topic and line.id < message_id),
                        key=lambda line: line.id, reverse=True)
        for line in recent[:3]:
            if parent is not None and line.id != parent:
                continue
            parent = line.parent
            if line.who == "Гойдик":
                continue
            text = gif_subject(line.text)
            if not text or not continues_joke(text):
                return text
        return ""

    def lines(self, exclude_id, *, topic=None, parent=None, query="", participants=()):
        pool = {line.id: line for line in self.recent if line.topic == topic
                and (exclude_id is None or line.id < exclude_id)}
        chain = set()
        while parent in pool and parent not in chain:
            chain.add(parent)
            parent = pool[parent].parent
        keys, tags = words(query), topics(query)
        def rank(line):
            match = len(keys & words(line.text)) + 2 * len(tags & topics(line.text))
            return line.id in chain, match, line.user_id in participants, line.id

        # Select by relevance, keep chronology inside the context sent to the model.
        chosen = sorted(pool.values(), key=rank, reverse=True)[:12]
        return [f"{line.who}: {line.text}" for line in sorted(chosen, key=lambda x: x.id)]

    def exchange(self, question, answer):
        self.private.extend([question, f"Гойдик: {answer}"])
        del self.private[:-HISTORY_LIMIT]
