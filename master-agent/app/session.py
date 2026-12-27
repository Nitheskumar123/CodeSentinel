import re
from dataclasses import dataclass, field

_FOLLOW_RE = re.compile(
    r"^\s*(?:and|also|then|so|but|what about|how about|why)\b"
    r"|\b(?:it|its|that|this|those|these|them|same|above|previous|there|again|too)\b", re.I)


def is_followup(question: str) -> bool:
    """Short question with a pronoun or a continuation word: 'and who calls it?'"""
    return len(question.split()) <= 14 and bool(_FOLLOW_RE.search(question))


@dataclass
class Session:
    last_repos: list = field(default_factory=list)
    last_question: str = ""
    last_targets: list = field(default_factory=list)      # call-graph symbols of the last trace

    def remember(self, repos, question: str, targets=None) -> None:
        self.last_repos = list(repos)
        self.last_question = question
        if targets:
            self.last_targets = list(targets)

