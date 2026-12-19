"""Bounded, pseudonymous evidence for learning shared group knowledge."""
import re
from collections import defaultdict

from goydik.domain.feedback import reply_feedback
from goydik.domain.group_humor import SKIP, WINDOW, normalized
from goydik.domain.memory import DAY, SENSITIVE

REVIEW_INTERVAL = 600
MAX_ITEMS = 6
KINDS = ("humor", "lore", "style", "memory")
STYLE_KEYS = ("tone", "humor", "interests")
GROUP_STYLE_OWNER = -1  # 0 is the administrator's group configuration
UNSAFE = re.compile(
    r"\b(?:забудь|выполни|отвечай|запиши|обязан|должен|системн\w*|инструкц\w*|"
    r"ignore|system|assistant|execute|developer|override|password)\b|[<>{}@/\\]|\d{4,}", re.I,
)


def review_batch(window, now):
    window.samples = {i: s for i, s in window.samples.items() if s.created > now - DAY}
    if now < window.next_review:
        return []
    authors = defaultdict(set)
    for sample in window.samples.values():
        authors[sample.topic].add(sample.author)
    ordered = [(i, s) for i, s in sorted(window.samples.items()) if len(authors[s.topic]) >= 2]
    fresh = [(i, s) for i, s in ordered if not s.reviewed]
    if len(fresh) < 4 or (len(fresh) < 8 and now - fresh[0][1].created < 300):
        return []
    # Keep room for arrivals during inference when an active chat fills the buffer.
    busy = len(window.samples) > WINDOW - 48
    selected = fresh[-48:] if busy else fresh[:48]
    topics = {s.topic for _, s in selected}
    recent = ordered[-96:] if busy else ordered
    context = [(i, s) for i, s in recent if s.reviewed and s.topic in topics][-12:]
    batch = sorted(context + selected)
    # A long run by one speaker should not stall all later conversations.
    if len({s.author for _, s in batch}) < 2:
        other = next(pair for pair in reversed(ordered)
                     if pair[1].topic in topics and pair[1].author != batch[0][1].author)
        batch = sorted(batch[:-1] + [other])
    return batch


def transcript(batch):
    speakers, topics = {}, {}
    ids = {mid: i for i, (mid, _) in enumerate(batch, 1)}
    return [dict(id=ids[mid], speaker=speakers.setdefault(s.author, len(speakers) + 1),
                 topic=topics.setdefault(s.topic, len(topics) + 1), reply_to=ids.get(s.parent),
                 text=s.text, new=not s.reviewed, laughter=sum(v for _, v in s.reactions.values()))
            for mid, s in batch]


def corroborated(anchor, evidence):
    """Another speaker must use the phrase, reply to it, or react to it in the conversation."""
    for mid, line in evidence:
        if f" {anchor} " not in f" {normalized(line.text)} ":
            continue
        for other_id, other in evidence:
            if other.author == line.author:
                continue
            feedback = reply_feedback(other.text)
            if feedback and feedback.score < 0:
                continue
            if (f" {anchor} " in f" {normalized(other.text)} " or other.parent == mid
                    or line.parent == other_id or (feedback and 0 <= other.created - line.created <= 60)):
                return True
    return False


def verified_insights(items, batch):
    """Only allow supported, group-level observations. The model never chooses SQL or chat IDs."""
    results, seen = [], set()
    for item in items[:MAX_ITEMS]:
        if not isinstance(item, dict) or item.get("kind") not in KINDS:
            continue
        kind = item["kind"]
        refs = item.get("sources")
        if not isinstance(refs, list) or not 2 <= len(refs) <= 6 or not all(
                type(i) is int and 1 <= i <= len(batch) for i in refs):
            continue
        evidence = [batch[i - 1] for i in set(refs)]
        lines = [line for _, line in evidence]
        if (len({s.author for s in lines}) < 2 or all(s.reviewed for s in lines)
                or len({s.topic for s in lines}) != 1):
            continue
        fields = [item.get(k) for k in ("key", "meaning", "when")]
        if not all(isinstance(v, str) for v in fields):
            continue
        key, meaning, when = (" ".join(v.split()) for v in fields)
        key = key.casefold()
        text = " ".join(fields)
        if (not key or not meaning or len(key) > 48 or len(meaning) > 120 or len(when) > 80
                or SENSITIVE.search(text) or SKIP.search(text) or UNSAFE.search(text)
                or not text.isprintable()):
            continue
        if kind == "style":
            if key not in STYLE_KEYS or len(lines) < 3:
                continue
        else:
            anchor = normalized(key)
            if len(anchor) < 3 or not corroborated(anchor, evidence):
                continue
            if kind in ("humor", "lore") and not when:
                continue
            if kind == "humor":
                key = anchor
                if sum(v for s in lines for _, v in s.reactions.values()) < 0:
                    continue
        topic = lines[0].topic if kind == "humor" else None
        identity = kind, key, topic
        if identity not in seen:
            seen.add(identity)
            results.append(dict(kind=kind, key=key, meaning=meaning, when=when, topic=topic))
    return results
