"""What a text itself says its abbreviations stand for: 'rheumatoid arthritis (RA)', 'RA (rheumatoid arthritis)'.

The idea, matching the letters of the short form to the words beside the bracket, is Schwartz and Hearst's
(Pac Symp Biocomput 2003:451-462); the rules here are our own. What is found only adds a search."""

from __future__ import annotations

import re

from .textsim import _STOP, fold, is_abbreviation, normalize

_BRACKET = re.compile(r"\(([^()]{2,120})\)")
_CLAUSE = re.compile(r"[.;:]\s|[()]")  # a long form does not run over these
_SHORT = re.compile(r"[\w\-\u2010\u2011]+")
_EDGES = " ,;:.'\"\u2018\u2019\u201c\u201d"


def _letters(text: str) -> str:
    return "".join(ch for ch in fold(text) if ch.isalnum())


def _by_initials(letters: str, words: list[str]) -> bool:
    """'EAE' for 'experimental autoimmune encephalomyelitis', 'CL' for 'corpus luteum'."""
    pieces = [(w, p) for w in words for p in re.split(r"[-\u2010\u2011/]", w) if _letters(p)]
    every = "".join(_letters(p)[0] for _, p in pieces)
    telling = "".join(_letters(p)[0] for w, p in pieces if w.lower() not in _STOP)
    return letters in (every, telling)


def _in_order(letters: str, words: list[str]) -> bool:
    """'COX2' for 'cyclooxygenase-2': its letters, in order, from the first letter of the phrase on."""
    held = _letters(" ".join(words))
    if not held.startswith(letters[0]) or (len(letters) == 2 and (len(words) > 1 or len(held) < 8)):
        return False  # two letters in order are found in nearly any two words
    at = 0
    for ch in letters:
        at = held.find(ch, at) + 1
        if not at:
            return False
    return True


def _stands_for(short: str, words: list[str]) -> bool:
    letters = _letters(short)
    said = " ".join(words)
    if not letters or not words or words[0].lower() in _STOP or len(_letters(said)) <= len(letters):
        return False
    if short.lower() in (w.strip(_EDGES).lower() for w in words):
        return False
    return _by_initials(letters, words) or _in_order(letters, words)


def _singular(short: str) -> str:
    """'MSC' for 'MSCs', as in mesenchymal stem cells."""
    return short[:-1] if short[-1] == "s" and short[-2:-1].isupper() else short


def _is_short(said: str) -> bool:
    return bool(_SHORT.fullmatch(said)) and is_abbreviation(said)


def _before(short: str, words: list[str]) -> str:
    """The words right before the bracket that the short form stands for: the fewest whose initials spell it,
    else the fewest that hold its letters in order."""
    most = min(len(words), 2 * len(_letters(short)), len(_letters(short)) + 5)
    runs = [words[-n:] for n in range(1, most + 1)]
    runs = [r for r in runs if _stands_for(short, r)]
    best = next((r for r in runs if _by_initials(_letters(short), r)), runs[0] if runs else [])
    return " ".join(best).strip(_EDGES)


def long_forms(text: str) -> dict[str, str]:
    """{abbreviation: what the text says it stands for}. One the text explains in two ways is left out."""
    found: dict[str, list[str]] = {}
    for m in _BRACKET.finditer(text or ""):
        inside = re.split(r"[;,]", m.group(1))[0].strip(_EDGES)
        words = _CLAUSE.split(text[max(0, m.start() - 300) : m.start()].rstrip())[-1].split()
        if _is_short(inside):
            short, long = _singular(inside), _before(_singular(inside), words)
        elif words and _is_short(last := words[-1].strip(_EDGES)) and _stands_for(_singular(last), inside.split()):
            short, long = _singular(last), inside
        else:
            continue
        if long:
            found.setdefault(short, []).append(long)
    return {s: longs[0] for s, longs in found.items() if len({normalize(x) for x in longs}) == 1}


def spelled_out(phrase: str, known: dict[str, str]) -> str:
    """The phrase with its abbreviations written in full: 'retinoic acid biosynthesis' for 'RA biosynthesis'.
    '' when it has none of them."""
    if not known:
        return ""
    short = "|".join(re.escape(s) for s in sorted(known, key=len, reverse=True))
    full = re.sub(rf"(?<![\w-])({short})s?(?![\w-])", lambda m: known[m.group(1)], phrase)
    return full if full != phrase else ""
