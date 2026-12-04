"""Small, dependency-free text similarity used to pick relevant examples and score labels."""

from __future__ import annotations

import itertools
import math
import re
from collections import Counter

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "which",
        "with",
        "within",
        "via",
        "can",
        "may",
        "also",
        "these",
        "those",
        "than",
        "then",
    ]
)


def singular(token: str) -> str:
    """Light plural folding so 'keratinocytes' compares equal to 'keratinocyte'.

    Applied to both sides of every comparison, so imperfect cases ('diabetes' -> 'diabete') still match.
    """
    if len(token) <= 3 or token.endswith(("ss", "us", "is")):
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("s"):
        return token[:-1]
    return token


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, fold plurals: 'Type-2 Diabetes!' -> 'type 2 diabete'."""
    return " ".join(singular(t) for t in _TOKEN.findall(text.lower()))


def tokens(text: str) -> list[str]:
    return [singular(t) for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def features(text: str) -> Counter:
    toks = tokens(text)
    feats = Counter(toks)
    feats.update(f"{a}_{b}" for a, b in itertools.pairwise(toks))
    return feats


def jaccard(a: str, b: str) -> float:
    sa, sb = set(tokens(a)), set(tokens(b))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


class TfidfIndex:
    """Cosine similarity over unigram+bigram TF-IDF. Fine for hundreds to low thousands of docs."""

    def __init__(self, docs: dict[str, str]):
        self.ids = list(docs)
        self.feats = {i: features(docs[i]) for i in self.ids}
        df: Counter = Counter()
        for f in self.feats.values():
            df.update(f.keys())
        n = max(len(self.ids), 1)
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1.0 for t, c in df.items()}
        self.vecs = {i: self._vec(f) for i, f in self.feats.items()}

    def _vec(self, f: Counter) -> dict[str, float]:
        v = {t: (1 + math.log(c)) * self.idf.get(t, 1.0) for t, c in f.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def query(self, text: str, k: int = 3, exclude: set[str] | None = None) -> list[tuple[str, float]]:
        q = self._vec(features(text))
        scores = []
        for i, v in self.vecs.items():
            if exclude and i in exclude:
                continue
            s = sum(w * v.get(t, 0.0) for t, w in q.items())
            if s > 0:
                scores.append((i, s))
        scores.sort(key=lambda x: -x[1])
        return scores[:k]
