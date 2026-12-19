"""Aggregate read models used by the Telegram admin views."""
from dataclasses import dataclass
from typing import NamedTuple


class ModelStats(NamedTuple):
    model: str
    attempts: int
    ok: int
    errors: int
    timeouts: int
    throttled: int
    cancelled: int
    blocked: int
    fallback: int
    parallel: int
    median: int | None
    p95: int | None


class Ranking(NamedTuple):
    label: str
    uses: int
    positive: int
    negative: int
    rated: int


@dataclass(frozen=True)
class Overview:
    chats: int
    actions: dict[str, int]
    intents: dict[str, int]
    positive: int
    negative: int
    rated: int
    elapsed_ms: int | None
    retries: int


class ReactionStats(NamedTuple):
    replies: int
    votes: int
    pending: int
    rated_pending: int


class QueueStats(NamedTuple):
    groups: int
    total: int
    mature: int
    max_mature: int
    ready_groups: int
    oldest_s: int
    rated: int
    batches: int
    empty: int
    last_batch: int | None
    last_notes: int | None
    archived: int
    group_styles: int = 0
    group_facts: int = 0
    auto_lore: int = 0


class MediaStats(NamedTuple):
    gifs: int
    described: int
    converted: int
    photos: int


class Adaptations(NamedTuple):
    tones_up: int
    tones_down: int
    faster: int
    slower: int
    suppressed: int
