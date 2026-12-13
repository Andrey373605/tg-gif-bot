"""Only the current group utterance and the actually delivered answer enter the archive."""
import re
from dataclasses import dataclass

from goydik.domain.dialogue import topics, words
from goydik.domain.group_humor import normalized
from goydik.domain.memory import SENSITIVE


@dataclass(frozen=True)
class Example:
    author: int
    prompt: str
    answer: str
    media: str = ""

    @classmethod
    def from_turn(cls, author, prompt, answer, media):
        prompt = re.sub(r"^/(?:goydik|g)(?:@\w+)?(?:\s+|$)", "", prompt, flags=re.I).strip()
        if not author or SENSITIVE.search("\n".join((prompt, answer, media))):
            return None
        return cls(author, prompt, answer, media)


def clean_notes(items):
    if not isinstance(items, list):
        return None
    notes = []
    for item in items[:3]:
        if not isinstance(item, dict):
            return None
        kind, keywords, note = (item.get(key) for key in ("kind", "keywords", "note"))
        if kind not in ("humor", "context") or not isinstance(keywords, str) or not isinstance(note, str):
            return None
        keywords = " ".join(keywords.split())[:100]
        note = " ".join(note.split())[:280]
        if keywords and note and not SENSITIVE.search(keywords + " " + note):
            candidate = {"kind": kind, "keywords": keywords, "note": note}
            if candidate not in notes:
                notes.append(candidate)
    return notes


def matching_notes(notes, text, *, humor, topic=None, explain=False):
    keys, themes = words(text), topics(text)
    phrase_text = f" {normalized(text)} "
    seen = set()
    ranked = []
    local = []
    for item in notes:
        note = item["note"]
        if note in seen or (item["kind"] == "humor" and not humor and not explain):
            continue
        terms = item["keywords"]
        if "phrase" in item:
            if item["topic"] == topic:
                direct = f" {item['phrase']} " in phrase_text
                overlap = len(keys & words(terms))
                if direct or (not explain and overlap >= 2):
                    local.append((direct, overlap, len(item["phrase"]), note))
            continue
        if explain:
            continue
        hits = 2 * len(keys & words(terms)) + len(themes & topics(terms))
        if hits:
            seen.add(note)
            ranked.append((hits, note))
    if local:
        return [max(local, key=lambda x: x[:3])[3]]
    return [note for _, note in sorted(ranked, reverse=True)[:3]]
