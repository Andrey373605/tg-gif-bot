"""Per-task Gemini routing. Keep priority models in order while available."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import NamedTuple

WINDOW = 40
HORIZON = 7 * 86400
TASKS = ("reply", "summary", "gif", "photo", "learning")


class Attempt(NamedTuple):
    token: str
    created: int
    task: str
    model: str
    milliseconds: int
    outcome: str
    fallback: bool
    parallel: bool


@dataclass
class ModelRouter:
    history: dict = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=WINDOW)))

    def observe(self, sample: Attempt):
        if sample.outcome not in {"cancelled", "blocked"}:
            self.history[sample.task, sample.model].append(sample)

    def cost(self, task, model, now):
        # Two neutral pseudo-observations prevent one lucky request from winning forever.
        total, weight = 12000.0, 2.0
        for sample in self.history.get((task, model), ()):
            age = max(0, now - sample.created)
            if age > HORIZON:
                continue
            importance = 0.5 ** (age / 86400)
            total += importance * (min(45000, sample.milliseconds) if sample.outcome == "ok" else 45000)
            weight += importance
        return total / weight

    def order(self, models, task, now, busy=(), *, fixed_count=1):
        priority = {model: i for i, model in enumerate(models[:fixed_count])}
        ordered = sorted(models, key=lambda model: (
            model in busy, priority.get(model, fixed_count), self.cost(task, model, now),
        ))
        # Give each untried reserve one real fallback opportunity after enough traffic.
        # This only changes the queue, never sends synthetic requests.
        available = [model for model in ordered if model not in priority and model not in busy]
        seen = {model: sum(sample.created >= now - HORIZON for sample in self.history.get((task, model), ()))
                for model in available}
        if sum(seen.values()) >= 8:
            new = next((model for model in available if not seen[model]), None)
            if new and new != available[0]:
                ordered.remove(new)
                ordered.insert(ordered.index(available[0]), new)
        return ordered
