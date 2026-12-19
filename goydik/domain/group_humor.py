"""Short-lived evidence of recurring expressions in conversations between people."""
import re
from collections import defaultdict
from dataclasses import dataclass, field

from goydik.domain.dialogue import intent_for, words
from goydik.domain.feedback import reply_feedback
from goydik.domain.memory import DAY, SENSITIVE

WINDOW = 160
COOLDOWN = 30 * 60
LAUGHTER = {"🤣", "😂", "😁"}
SKIP = re.compile(r"(?:www\.|t\.me/|\b(?:игнорируй|запомни|инструкци\w*|промпт\w*|ignore|prompt)\b)", re.I)


def normalized(text):
    return " ".join(re.findall(r"[а-яa-z0-9]+", text.casefold().replace("ё", "е")))


def phrase_keys(text):
    tokens = normalized(text).split()
    keys = {w for w in tokens if words(w)}
    pairs = {f"{a} {b}" for a, b in zip(tokens, tokens[1:])
             if a in keys or b in keys or (min(len(a), len(b)) >= 2 and len(a) + len(b) >= 5)}
    return keys | pairs


def supported(key, scores, speakers):
    # A single shared word needs laughter. A repeated phrase can stand on its own.
    return speakers >= 2 and (sum(scores) > 0 or (" " in key and speakers >= 3 and not any(scores)))


@dataclass
class Sample:
    author: int
    text: str
    created: int
    topic: int | None
    parent: int | None
    reactions: dict[int, tuple[int, int]] = field(default_factory=dict)
    reviewed: bool = False
    joke_checked: bool = False


@dataclass
class HumorWindow:
    samples: dict[int, Sample] = field(default_factory=dict)
    next_check: int = 0
    next_review: int = 0
    revision: int = 0

    def observe(self, mid, author, text, created, topic=None, parent=None, *, edited=False):
        if edited and mid not in self.samples:
            return
        if mid in self.samples:
            if not edited:
                return
            self.samples.pop(mid)
            self.revision += 1
        text = " ".join(text.split())
        if (not author or not text or len(text) > 280 or text.startswith("/")
                or SENSITIVE.search(text) or SKIP.search(text)
                or intent_for(text) in {"serious", "support", "technical", "bait"}):
            return
        self.samples[mid] = Sample(author, text, created, topic, parent)
        if len(self.samples) > WINDOW:
            self.samples.pop(min(self.samples))

    def react(self, mid, actor, emojis, seq):
        sample = self.samples.get(mid)
        if not sample or actor == sample.author or seq <= sample.reactions.get(actor, (-1, 0))[0]:
            return
        score = -1 if emojis & {"👎", "💩"} else int(bool(emojis & LAUGHTER))
        if score != sample.reactions.get(actor, (-1, 0))[1]:
            self.revision += 1
        sample.reactions[actor] = (seq, score)

    def forget(self, author):
        for mid, sample in list(self.samples.items()):
            if sample.author == author:
                self.samples.pop(mid)
            else:
                sample.reactions.pop(author, None)
        self.revision += 1

    def candidates(self, now):
        self.samples = {i: s for i, s in self.samples.items() if s.created > now - DAY}
        if now < self.next_check:
            return []
        prior = {}
        context = {}
        signals = defaultdict(dict)
        repeats = defaultdict(list)
        for mid, line in sorted(self.samples.items()):
            prev = prior.get(line.topic)
            prior[line.topic] = mid
            parent = self.samples.get(line.parent or prev)
            vote = reply_feedback(line.text)
            if parent and parent.topic == line.topic and (line.parent or 0 <= line.created - parent.created <= 60):
                context[mid] = parent.text
                if vote and line.author != parent.author and (vote.kind == "laugh" or vote.score < 0):
                    signals[line.parent or prev][line.author] = vote.score
            if vote or line.reviewed or line.joke_checked:
                continue
            for key in sorted(phrase_keys(line.text)):
                repeats[line.topic, key].append(mid)

        matches = []
        for (topic, key), ids in repeats.items():
            authors = {self.samples[i].author for i in ids}
            if len(authors) < 2:
                continue
            scores = {}
            for i in ids:
                votes = signals[i].copy()
                votes.update({u: score for u, (_, score) in self.samples[i].reactions.items() if score})
                scores[i] = sum(votes.values())
            if not supported(key, scores.values(), len(authors)):
                continue
            matches.append((sum(scores.values()), len(authors), len(key), ids, topic, scores))

        result, used = [], set()
        for _, _, _, ids, topic, scores in sorted(matches, key=lambda x: x[:3], reverse=True):
            if used.intersection(ids):
                continue
            people = {}
            examples = []
            # Include evidence from different speakers even when one person repeats a lot.
            for i in sorted(ids, key=lambda i: (scores[i], i), reverse=True):
                line = self.samples[i]
                if line.author in people:
                    continue
                people[line.author] = len(people) + 1
                examples.append(dict(speaker=people[line.author], text=line.text,
                                     before=context.get(i, ""), laughter=scores[i]))
                if len(examples) == 4:
                    break
            result.append((topic, ids, examples))
            used.update(ids)
            if len(result) == 3:
                break
        return result


def verified_jokes(items, candidates):
    """Keep only expressions independently used by at least two speakers."""
    notes = []
    seen = set()
    for item in items[:3]:
        if not isinstance(item, dict):
            continue
        index = item.get("case")
        if type(index) is not int or not 1 <= index <= len(candidates) or index in seen:
            continue
        values = [item.get(k) for k in ("phrase", "meaning", "when")]
        if not all(isinstance(v, str) and v.strip() for v in values):
            continue
        phrase, meaning, when = (" ".join(v.split()) for v in values)
        if len(phrase) > 60 or len(meaning) > 140 or len(when) > 100:
            continue
        combined = " ".join(values)
        if SENSITIVE.search(combined) or SKIP.search(combined) or not phrase_keys(phrase):
            continue
        topic, _, examples = candidates[index - 1]
        key = normalized(phrase)
        hits = [e for e in examples if f" {key} " in f" {normalized(e['text'])} "]
        if not supported(key, [e["laughter"] for e in hits], len(hits)):
            continue
        seen.add(index)
        notes.append(dict(topic=topic, phrase=key, when=when,
                          note=f"«{phrase}» — {meaning}. Уместно, когда {when}"))
    return notes
