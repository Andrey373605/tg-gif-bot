"""Only the current group utterance and the actually delivered answer enter the archive."""
import re
from dataclasses import dataclass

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
