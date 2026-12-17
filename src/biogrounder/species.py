"""Which species a text names, and which of them genes are not searched in (config.yaml gene_species).

Used to label a gene of a searched species as what it is when the text is about another one: for 'Bsep' in
rat hepatocytes, mouse Abcb11 is the counterpart of the text's gene and not the text's gene itself."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from .genes import _TAXA

# The animals whose genes a text about them means. A virus, a bacterium or a plant it may name besides says
# nothing of whose genes it is about ('ACE2' beside SARS-CoV-2).
_SCIENTIFIC = {
    9606: "Homo sapiens",
    10090: "Mus musculus",
    10116: "Rattus norvegicus",
    7955: "Danio rerio",
    7227: "Drosophila melanogaster",
    6239: "Caenorhabditis elegans",
    9823: "Sus scrofa",
    9615: "Canis lupus familiaris",
    9685: "Felis catus",
    9986: "Oryctolagus cuniculus",
    10141: "Cavia porcellus",
    10036: "Mesocricetus auratus",
    10029: "Cricetulus griseus",
    9913: "Bos taurus",
    9940: "Ovis aries",
    9925: "Capra hircus",
    9796: "Equus caballus",
    9031: "Gallus gallus",
    9544: "Macaca mulatta",
    9541: "Macaca fascicularis",
    9598: "Pan troglodytes",
    8364: "Xenopus tropicalis",
    8355: "Xenopus laevis",
}
# A text's organism may be grounded to the genus ('Mus <genus>'), which is still that species for this purpose.
_GENUS = {"homo": 9606, "mus": 10090, "rattus": 10116, "danio": 7955, "drosophila": 7227}
# The names MyGene.info takes for species in gene_species, beside those gene labels use ('human', 'mouse', ...).
_MYGENE = {"fruitfly": 7227, "nematode": 6239, "pig": 9823, "frog": 8364}
_WORDS = {
    **dict.fromkeys(("human", "humans", "patient", "patients"), 9606),
    **dict.fromkeys(("mouse", "mice", "murine"), 10090),
    **dict.fromkeys(("rat", "rats"), 10116),
    "zebrafish": 7955,
    **dict.fromkeys(("pig", "pigs", "porcine"), 9823),
    **dict.fromkeys(("dog", "dogs"), 9615),
    **dict.fromkeys(("rabbit", "rabbits"), 9986),
    **dict.fromkeys(("guinea pig", "guinea pigs"), 10141),
    **dict.fromkeys(("cow", "cows", "bovine"), 9913),
    **dict.fromkeys(("sheep", "ovine"), 9940),
    **dict.fromkeys(("chicken", "chickens", "chick"), 9031),
    "rhesus": 9544,
    "cynomolgus": 9541,
}
# A word of its own, not part of a name: not 'PIG-A' or 'DOG-1' (human genes), nor 'non-human'.
_WORD = re.compile(
    r"(?<![\w-])(" + "|".join(sorted(_WORDS, key=len, reverse=True)) + r")(?!\w|-(?!derived\b))", re.IGNORECASE
)
# Phrases whose species word does not say whose genes a text is about: reagents, what cells are grown in, a
# virus, a gene's old name.
_NOT_THE_SPECIES = re.compile(
    r"\bserum\b|\banti-|antibod|virus|\brat sarcoma\b|\bchicken ovalbumin\b"
    r"|\b(sheep|rabbit|chicken|chick|guinea pig) (red blood cells?|erythrocytes?|rbcs?)\b",
    re.IGNORECASE,
)
# What a text's reagents are raised in or against: 'anti-mouse IgG', 'mouse monoclonal antibody', '10% mouse serum';
# but 'raised in mouse serum' names a sample.
_RAISED_IN = r"(?:human|mouse|murine|rat|rabbit|goat|donkey|sheep|chicken|hamster|guinea pig|bovine|porcine)"
_REAGENT = re.compile(
    rf"\b(?:{_RAISED_IN} )?anti[- ][\w-]+"
    rf"|\b{_RAISED_IN} (?:(?:monoclonal|polyclonal|primary|secondary) )?(?:antibod(?:y|ies)|antiserum|igg\w*)\b"
    rf"|(?<!\bin )(?<!\bof )(?<!\bfrom )\b{_RAISED_IN} serum\b"
    rf"|\b{_RAISED_IN} (?:monoclonal|polyclonal)\b",
    re.IGNORECASE,
)
# Concepts whose own words say which species the material or the gene is from ('primary rat hepatocytes').
_SAYS_SPECIES = {"cell_type", "anatomy", "gene", "genotype"}
_IN_LABEL = re.compile(r"\(([^)]+)\)")


class Species(NamedTuple):
    taxon: int
    name: str  # as a gene's label writes it: 'rat', or 'taxon 9615' for one without a short name
    label: str  # as a person is told: 'Rattus norvegicus'


class Concept(NamedTuple):
    kind: str
    phrases: list[str]
    curie: str | None = None  # an organism's ID and label, chosen or best offered
    label: str | None = None
    origin: tuple[int, ...] = ()  # the species a cell line is from, as its record says


class TextSpecies(NamedTuple):
    named: dict[int, Species]  # the species the text is about, by its organisms and what its material is called
    evident: set[int]  # every species there is any sign of: these, its cell lines', and any species word
    from_source: bool = False  # said by where the method's material comes from, and by nothing else
    in_words: frozenset[int] = frozenset()  # those the text has a word for ('mice'), its reagents' left out

    def shows(self, gene_species: str) -> bool:
        """Whether a gene whose label says this species ('mouse') may be the text's own."""
        return any(_species(t).name == gene_species for t in self.evident)


def _species(taxon: int, label: str | None = None) -> Species:
    return Species(taxon, _TAXA.get(taxon, f"taxon {taxon}"), label or _SCIENTIFIC.get(taxon, f"taxon {taxon}"))


def taxon_called(words: str) -> int | None:
    """9606 for 'Homo sapiens' or 'Homo sapiens (Human)'."""
    return next((t for t, name in _SCIENTIFIC.items() if words.startswith(name)), None)


def _said(phrase: str) -> list[int]:
    return [_WORDS[w.lower()] for w in _WORD.findall(phrase)]


def taxon_named(words: str) -> int | None:
    """The species a word or name for it means: 10090 for 'mouse', 'mice', 'murine' or 'Mus musculus'."""
    w = " ".join(words.split()).lower()
    return _WORDS.get(w) or next((t for t, name in _SCIENTIFIC.items() if w == name.lower()), None)


def scientific_name(taxon: int) -> str | None:
    return _SCIENTIFIC.get(taxon)


def taxa_in(phrase: str) -> set[int]:
    """The species words in a phrase say, by their taxon."""
    return set(_said(phrase))


def species_of(concepts: Iterable[Concept], text: str = "", sources: Iterable[Concept] | None = None) -> TextSpecies:
    """The species a text is about: its organisms (by their ID), and the species words in what its cell types,
    tissues and genes are called. Looser signs (a cell line's origin, a species word anywhere) only count
    against calling a gene another species' than the text's.

    Where the text says what the method's material comes from (`sources`, with a cell line's species as its
    origin), that alone says it: an animal it only replaces or is compared with, or a reagent's, says nothing of
    whose genes are meant."""
    if sources is not None:
        sources = list(sources)
        named = dict(species_of(sources).named)
        for t in {t for c in sources for t in c.origin}:
            named.setdefault(t, _species(t))
        if named:
            return TextSpecies(named, set(named), True, frozenset(named))
    named: dict[int, Species] = {}
    evident = set(_said(text))
    for c in concepts:
        taxon = (c.curie or "").removeprefix("NCBITaxon:")
        if c.kind == "organism" and c.curie and c.curie.startswith("NCBITaxon:") and taxon.isdigit():
            genus = _GENUS.get((c.label or "").split(" ")[0].lower()) if int(taxon) not in _TAXA else None
            found = [_species(genus or int(taxon), c.label)]
        elif c.kind in _SAYS_SPECIES or (c.kind == "organism" and not c.curie):
            found = [_species(t) for p in c.phrases if p and not _NOT_THE_SPECIES.search(p) for t in _said(p)]
        else:
            found = []
        for s in found:
            named.setdefault(s.taxon, s)
        evident |= {*c.origin, *(t for p in c.phrases if p for t in _said(p))}
    return TextSpecies(named, evident | set(named), in_words=frozenset(_said(_REAGENT.sub(" ; ", text))))


def is_searched(taxon: int, gene_species: str) -> bool:
    searched = {s.strip().lower() for s in gene_species.split(",") if s.strip()}
    by_name = {n for n, t in _MYGENE.items() if t == taxon} | {_species(taxon).name, str(taxon), "all"}
    return bool(searched & by_name)


def searched_taxa(gene_species: str) -> list[int]:
    """The animals genes are searched in, by taxon, in the order gene_species names them."""
    order = [s.strip().lower() for s in gene_species.split(",") if s.strip()]
    found = [t for t in _SCIENTIFIC if is_searched(t, gene_species)]
    return sorted(found, key=lambda t: next((n for n, o in enumerate(order) if is_searched(t, o)), len(order)))


def not_searched(named: dict[int, Species], gene_species: str) -> list[Species]:
    """Those of the named species, animals only, that genes are not searched in."""
    return [s for s in named.values() if s.taxon in _SCIENTIFIC and not is_searched(s.taxon, gene_species)]


def gene_species_of(label: str | None) -> str | None:
    """'mouse' for 'Abcb11 (mouse): ATP-binding cassette ...'."""
    m = _IN_LABEL.search((label or "").split(":")[0])
    return m.group(1) if m else None
