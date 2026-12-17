"""Small, dependency-free text similarity used to pick relevant examples and score labels."""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from collections import Counter

_TOKEN = re.compile(r"[^\W_]+")  # letters and digits of any alphabet
# Greek letters are spelled out, as ontology labels spell them: 'TGF-β' compares equal to 'TGF-beta'.
# Built from the Unicode names (GREEK SMALL LETTER ALPHA ... OMEGA); Unicode spells lambda 'LAMDA'.
_GREEK = {
    cp: unicodedata.name(chr(cp)).rsplit(" ", 1)[-1].lower().replace("lamda", "lambda") for cp in range(0x3B1, 0x3CA)
}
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


def fold(text: str) -> str:
    """Lower case, Greek letters spelled out, accents removed: 'Café TGF-β' -> 'cafe tgf-beta'.
    The micro sign of a unit becomes 'u', as units are typed without it (ul, uM)."""
    text = unicodedata.normalize("NFKD", text.replace("µ", "u").casefold().translate(_GREEK))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def plain(text: str) -> str:
    """Like normalize(), but plurals are kept: for words where a final 's' is not a plural ('AIDS')."""
    return " ".join(_TOKEN.findall(fold(text)))


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, fold plurals: 'Type-2 Diabetes!' -> 'type 2 diabete'."""
    return " ".join(singular(t) for t in _TOKEN.findall(fold(text)))


def tokens(text: str) -> list[str]:
    return [singular(t) for t in _TOKEN.findall(fold(text)) if t not in _STOP]


def is_abbreviation(phrase: str) -> bool:
    """Is this one short word written like an abbreviation: 'AD', 'p38', 'IL-6', 'iPSCs'? It may stand for
    something else in the next text. 'mice' and 'Lep' are not: no capital after the first letter, and no digit.
    Nor is a strain's name with a slash ('C57BL/6')."""
    said = phrase.strip()
    letters = "".join(ch for ch in said if ch.isalnum())
    if letters[-1:] == "s" and letters[-2:-1].isupper():
        letters = letters[:-1]  # 'iPSCs'
    if any(ch.isspace() or ch == "/" for ch in said) or not 1 < len(letters) <= 6:
        return False
    digit = any(ch.isdigit() for ch in letters)
    return any(ch.isupper() for ch in letters[1:]) or (digit and any(ch.isalpha() for ch in letters))


# Words that leave an abbreviation as open as it was: 'AD patients', 'the AD model'.
_WHOSE = frozenset(
    [
        "a",
        "an",
        "the",
        "of",
        "in",
        "with",
        "human",
        "person",
        "people",
        "patient",
        "subject",
        "individual",
        "man",
        "woman",
        "child",
        "control",
        "case",
        "group",
        "cohort",
        "mouse",
        "mice",
        "rat",
        "animal",
        "model",
        "cell",
        "disease",
        "gene",
        "protein",
    ]
)


def rests_on_abbreviation(phrase: str) -> bool:
    """Is an abbreviation all this phrase says: 'AD', 'AD patients', 'the p38 gene'? Not 'ER stress'."""
    words = [w.strip(",;:()") for w in phrase.split()]
    telling = [w for w in words if normalize(w) not in _WHOSE and singular(w.lower()) not in _WHOSE]
    return bool(telling) and all(is_abbreviation(w) for w in telling)


# Words that join two noun phrases. In 'cancer of the lung' the head is not the last word, so such a
# phrase is never shortened.
_JOINERS = frozenset(
    [
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "by",
        "with",
        "without",
        "and",
        "or",
        "versus",
        "vs",
        "per",
        "via",
        "into",
        "onto",
        "within",
        "during",
        "after",
        "before",
    ]
)


# A phrase that says a thing is absent or opposed does not name a kind of that thing: 'no seizures' is not a
# seizure, and a 'non-ciliated cell' is not a ciliated cell. Such a phrase is never shortened.
_NEGATORS = frozenset(
    ["no", "not", "non", "never", "none", "absent", "lacking", "lack", "lacks", "neither", "nor", "anti", "negative"]
)
# Single words that name nearly everything of their kind. A hit on one says nothing about the phrase
# ('cell' for 'EpiAirway cells', 'assay' for 'local lymph node assay'), so it is not offered.
_GENERIC = frozenset(
    [
        "cell",
        "assay",
        "drug",
        "test",
        "model",
        "method",
        "tissue",
        "disease",
        "disorder",
        "syndrome",
        "gene",
        "protein",
        "study",
        "sample",
        "compound",
        "chemical",
        "substance",
        "molecule",
        "material",
        "agent",
        "system",
        "culture",
        "organ",
        "animal",
        "patient",
        "treatment",
        "analysis",
        "procedure",
        "device",
        "process",
        "activity",
        "level",
        "line",
        "type",
        "effect",
        "response",
    ]
)


def shorter_forms(phrase: str, limit: int = 4) -> list[str]:
    """The phrase with its leading words dropped one at a time, longest first:
    'primary rat hepatocytes' -> ['rat hepatocytes', 'hepatocytes'].

    English puts describing words in front of the thing described, so each shorter form names
    something broader. Nothing is returned for a single word, for a phrase with a joining word, or for one
    with a negating word ('no seizures', 'non-ciliated epithelial cells'); and a form that is only a word
    like 'cell' or 'assay' is left out."""
    words = phrase.split()
    plain = [w.lower().strip(",;:()") for w in words]
    if len(words) < 2 or any(w in _JOINERS for w in plain):
        return []
    if any(part in _NEGATORS for w in plain for part in re.split(r"[-\u2010\u2011]", w)):
        return []
    forms = [" ".join(words[i:]) for i in range(1, len(words))]
    return [f for f in forms if len(normalize(f)) > 2 and normalize(f) not in _GENERIC][-limit:]


def named_by_end(phrase: str, names: list[str]) -> str:
    """The shorter form of the phrase that is one of these names, when the phrase itself is not:
    'hepatocytes' for 'primary rat hepatocytes' against the label 'hepatocyte'. '' otherwise, and also when
    the phrase begins with a name: in 'Duchenne muscular dystrophy (DMD)' what follows the name adds nothing."""
    said = tokens(phrase)
    named = [t for n in names if n and (t := tokens(n))]
    if any(said[: len(t)] == t for t in named):
        return ""
    keys = {" ".join(t) for t in named}
    return next((f for f in shorter_forms(phrase) if " ".join(tokens(f)) in keys), "")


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
