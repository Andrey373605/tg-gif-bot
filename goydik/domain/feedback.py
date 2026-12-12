"""Small, reversible adjustments from ratings on distinct delivered messages."""
from dataclasses import dataclass, field

MIN_RATED = 3
FEEDBACK_LIMIT = 500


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
