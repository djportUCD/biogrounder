"""How a gene's name is written, and whether two spellings are one name.

Papers write 'TGF-β', 'IL-1β' and 'TARC/CCL17'; the databases list 'TGF-beta', 'IL1-BETA' and the two names
apart. Used by the gene search (genes.py), the protein-name search (sources.py) and the ranking (grounding.py),
so that all three agree on what a match is."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from .textsim import _GREEK, jaccard, normalize

OFFICIAL = 1.0  # the gene's symbol or its full name
OTHER_NAME = 0.7  # another name on its record
BY_LETTER = 0.65  # only with a Greek letter written as a Latin one: 'TNFA' for TNF-alpha

_DASHES = re.compile("[\u2010-\u2015\u2212]")
_WORDS = {name: name[0] for name in _GREEK.values()}


def _greek_pieces() -> re.Pattern[str]:
    """A Greek letter's name as a piece of a gene's: 'TNF-alpha', 'IL1beta', 'NFkappaB'. Not in 'alphabet', nor in
    the symbols PIGR, NUMB and Gpi1: in capitals it stands alone, and a short one does not follow a lone capital."""
    long = [w for w in _WORDS if len(w) > 3]
    short = [w for w in _WORDS if len(w) <= 3]

    def either(words: list[str]) -> str:  # 'alpha' or 'Alpha'
        return "|".join(f"[{w[0].upper()}{w[0]}]{w[1:]}" for w in words)

    capitals = "|".join(w.upper() for w in sorted(_WORDS, key=len, reverse=True))
    return re.compile(
        rf"((?<![a-z])(?:{either(long)})(?![a-z])"
        rf"|(?<![a-z])(?<!\b[A-Z])(?:{either(short)})(?![a-z])"
        rf"|(?<![A-Za-z])(?:{capitals})(?![A-Za-z]))"
    )


_SPELLED = _greek_pieces()
# Only after something is it written as a Latin letter: 'TNFa', 'NFkB'; RhoA is not RA.
_AFTER_A_NAME = re.compile(r"(?<=[A-Za-z0-9])([\s\-]*)" + _SPELLED.pattern)
# 'Ca2+', 'Na+', 'Cl-': beside a gene's name ('Ca2+/CaMKII') it is no second gene (Ca2 is carbonic anhydrase 2).
_ION = re.compile(r"(?:H|Li|Na|K|Mg|Ca|Mn|Fe|Co|Ni|Cu|Zn|Cd|Ba|Cl)(?:\d?[+-]|\(\d?[+-]\))")
_SEPARATORS = re.compile(r"[\s\-_]+")
_NUMBERED = re.compile(r"(.*[A-Za-z\u0370-\u03ff]-?)(\d{1,2})((?:/\d{1,2})+)")  # 'ERK1/2', 'Smad2/3'
_LABEL = re.compile(r"(.*?) \([^()]*\)(?:: ?(.*))?", re.DOTALL)  # 'Tnf (mouse): tumor necrosis factor'


def spelled(name: str) -> str:
    """The name on one line, with plain dashes and Greek letters written out: 'IL-1β' -> 'IL-1beta'."""
    said = _DASHES.sub("-", " ".join(name.split())).replace("\u00b5", "\u03bc")  # the micro sign is no Greek letter
    return "".join(_GREEK.get(ord(ch.lower()), ch) if len(ch.lower()) == 1 else ch for ch in said)


def key(name: str) -> str:
    """What two spellings of one name have in common: 'IL-1 beta', 'IL1-BETA' and 'IL-1β' are all 'il1beta'.
    Numbers side by side stay apart: '14-3-3' is not '1433'."""
    return re.sub(r"(?<=\d) (?=\d)", "_", normalize(spelled(name))).replace(" ", "")


def _by_letter(name: str) -> str:
    """'TNF-alpha' -> 'TNF-a'."""
    return _AFTER_A_NAME.sub(lambda m: m.group(1) + _WORDS[m.group(2).lower()], spelled(name))


def apart(name: str) -> str:
    """The name's pieces, Greek letters too: 'NF-κB' -> 'NF kappa B'."""
    return " ".join(p for p in _SEPARATORS.split(_SPELLED.sub(r" \1 ", spelled(name))) if p)


def spellings(name: str) -> list[str]:
    """The ways the databases may write this name, as it is written first. They compare names piece by piece, so
    'TNFalpha' does not find 'TNF-alpha'."""
    said = spelled(name)
    pieces = apart(name).split()
    out = [said, "-".join(pieces), " ".join(pieces), "".join(pieces)]
    if _SPELLED.search(said):
        out.append(re.sub(r"[\s\-]*\x00", "-", _SPELLED.sub("\x00\\1", said.replace("-", ""))).strip("-"))  # IL1-beta
        letters = _by_letter(name)
        out += [letters, _SEPARATORS.sub("", letters)]
    return list(dict.fromkeys(s for s in out if s))


def parts(name: str) -> list[str]:
    """The names a slash joins, or none: 'TARC/CCL17' -> TARC, CCL17, and 'ERK1/2' -> ERK1, ERK2. Not a name with
    a slash of its own ('C/EBPβ'), nor words ('Ly6/PLAUR domain-containing protein 3'). An ion is left out."""
    said = " ".join(name.split())
    if m := _NUMBERED.fullmatch(said):
        return [m.group(1) + n for n in (m.group(2), *m.group(3).strip("/").split("/"))]
    found = [p.strip() for p in said.split("/")]
    if not 1 < len(found) <= 4 or any(" " in p or len(p) < 2 or not any(ch.isalpha() for ch in p) for p in found):
        return []
    return [p for p in found if not _ION.fullmatch(_DASHES.sub("-", p))]


def how_named(wanted: Collection[str], symbol: str, name: str, others: Iterable[str]) -> float:
    """How a gene of this symbol, full name and other names is called by one of the wanted names; 0 if it is not."""
    asked = {key(w) for w in wanted} - {""}
    own, rest = {key(symbol), key(name)} - {""}, {key(o) for o in others} - {""}
    if own & asked:
        return OFFICIAL
    if rest & asked:
        return OTHER_NAME
    letters = {key(_by_letter(w)) for w in wanted} - asked
    return BY_LETTER if letters & (own | rest) else 0.0


def symbol_and_name(label: str) -> tuple[str, str]:
    """('Tnf', 'tumor necrosis factor') for 'Tnf (mouse): tumor necrosis factor'."""
    m = _LABEL.fullmatch(label)
    if m:
        return m.group(1), m.group(2) or ""
    symbol, _, name = label.partition(":")
    return symbol.strip(), name.strip()


def likeness(label: str, synonyms: Iterable[str], wanted: Collection[str]) -> float:
    """how_named() for a gene as the search offers it; for one the wording does not name, the words they share."""
    symbol, name = symbol_and_name(label)
    if fit := how_named(wanted, symbol, name, synonyms):
        return fit
    ours = [normalize(label.split(":")[0]), normalize(name)]
    return 0.5 * max((jaccard(o, normalize(w)) for o in ours for w in wanted if o), default=0.0)
