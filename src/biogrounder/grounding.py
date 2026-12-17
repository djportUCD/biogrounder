"""Turn mentions into ranked ontology candidates, nudged by what curators have taught it.

Candidates come from the core search (OLS, MyGene) plus any outside helpers in sources.yaml that
cover the concept's kind. Agreement between sources raises a candidate's score; helpers can only
add IDs from ontologies the kind allows (or that they are the authority for, like Reactome).
"""

from __future__ import annotations

import asyncio
import re

from .genenames import apart, likeness, parts, spelled, symbol_and_name
from .genes import GeneClient
from .knowledge import KnowledgeStore, holds_elsewhere
from .models import Candidate, Grounding, Mention, SaidSource
from .ols import OLSClient
from .sources import Partial, SourceRegistry
from .species import (
    Concept,
    TextSpecies,
    gene_species_of,
    is_searched,
    not_searched,
    searched_taxa,
    species_of,
    taxon_called,
)
from .textsim import is_abbreviation, jaccard, normalize, shorter_forms
from .validation import NAMED_SHORT, in_text

CONFIRMED_BOOST = 2.0  # always above any learned boost: a person's word beats usage
LEARNED_BOOST = 0.3  # similar wording
LEARNED_EXACT_BOOST = 1.2  # identical wording (after normalising case, punctuation, plurals)
REJECT_PENALTY = 2.5


# International / British and US spellings of the same word (indometacin / indomethacin, aciclovir / acyclovir,
# sulphate / sulfate, haemoglobin / hemoglobin, oestrogen / estrogen, tumour / tumor). Only these rules: a
# general fuzzy match would call different substances the same (insulin / inulin, cortisol / cortisone).
_SPELLING = [("ph", "f"), ("th", "t"), ("ae", "e"), ("oe", "e"), ("our", "or"), ("y", "i")]


def _spelling_key(text: str) -> str:
    for a, b in _SPELLING:
        text = text.replace(a, b)
    return text


def _same_spelling(a: str, b: str) -> bool:
    return a != b and min(len(a), len(b)) >= 5 and _spelling_key(a) == _spelling_key(b)


def _line_key(name: str) -> str:
    """A cell line's name without 'cell' / 'cell line' after it and without spaces (on normalised text)."""
    for tail in (" cell line", " cell", " line"):
        name = name.removesuffix(tail)
    return name.replace(" ", "")


RANK_WEIGHT = 0.5  # weight of a source's own ranking against the name match (_fit)
NAMED = 0.65  # a name match at least this good (label, synonym or spelling variant) means the phrase was found
ABOVE_TWIN = 0.05  # how far the gene of the text's species goes above the same gene of another
BELOW_WORDING = 0.1  # how far a term only an abbreviation names stays below one the full wording names
SHORTER_FIT = 0.35  # a term that names only the end of the phrase: below a good match on the whole phrase
# Kinds whose names do not end in the thing named ('A549 cells', 'Lep gene', '22q11.2 deletion').
NO_SHORTER = frozenset({"gene", "cell_line", "chromosome", "genotype"})


_LINE_SPECIES = re.compile(r"\bspecies: ([^;]+)")


def offered_concept(g: Grounding) -> Concept:
    """What a phrase and the best candidate for it say of the text's species."""
    top = g.candidates[0] if g.candidates else None
    origin: tuple[int, ...] = ()
    if top is not None and g.mention.kind == "cell_line":  # 'Cancer cell line; species: Homo sapiens (Human); ...'
        m = _LINE_SPECIES.search(top.definition)
        taxon = taxon_called(m.group(1)) if m else None
        origin = (taxon,) if taxon else ()
    phrases = [g.mention.text, g.mention.query]
    return Concept(g.mention.kind, phrases, top.curie if top else None, top.label if top else None, origin)


class Grounder:
    def __init__(self, store: KnowledgeStore, ols: OLSClient, genes: GeneClient, sources: SourceRegistry):
        self.store = store
        self.ols = ols
        self.genes = genes
        self.sources = sources

    async def ground_many(
        self,
        mentions: list[Mention],
        ontologies: list[str] | None = None,
        text: str = "",
        sources: list[SaidSource] | None = None,
    ) -> list[Grounding]:
        groundings = list(await asyncio.gather(*(self.ground(m, ontologies) for m in mentions)))
        about = species_of((offered_concept(g) for g in groundings), text, self._source_concepts(sources, groundings))
        # A cell line the method only replaces says nothing of the species, once the source is known.
        lines = set() if about.from_source else {t for g in groundings for t in offered_concept(g).origin}
        await self._put_own_species_first(groundings, about, lines)
        await self._mark_counterparts(groundings, about, lines)
        return groundings

    @staticmethod
    def _source_concepts(sources: list[SaidSource] | None, groundings: list[Grounding]) -> list[Concept] | None:
        """What a reading said the method's material comes from, as the species code reads concepts: an organism
        by its words, a cell line by the species its best candidate records."""
        if sources is None:
            return None
        out = []
        for s in sources:
            lines = [g for g in groundings if g.mention.kind == "cell_line" and in_text(s.quote, g.mention.text)]
            origin = tuple(t for g in lines for t in offered_concept(g).origin)
            out.append(Concept("organism", [s.organism] if s.organism else [], None, None, origin))
        return out

    async def _put_own_species_first(self, groundings: list[Grounding], about: TextSpecies, lines: set[int]) -> None:
        """When the text is about one of the species genes are searched in and no other of them (by its concepts,
        or where they name none of these, by its words: 'rat aorta or human saphenous vein'), its gene goes above
        the same gene of the others: Casp3 above CASP3 in a text on mice. Where the search found only the other
        species' gene (a name is often recorded for one of the two), its recorded orthologue is added."""
        gene_species = str(self.store.config.get("gene_species", "human,mouse"))
        searched = searched_taxa(gene_species)
        own = [t for t in searched if t in about.named or t in lines] or [t for t in searched if t in about.in_words]
        # Nothing says the species, or only that of a virus: the first of gene_species.
        silent = not own and not not_searched(about.named, gene_species)
        if silent:
            own = searched[:1]
        if len(own) != 1 or len(searched) < 2:
            return
        species = species_of([Concept("organism", [], f"NCBITaxon:{own[0]}")]).named[own[0]].name

        def twin(c: Candidate) -> str:
            return symbol_and_name(c.label)[0].casefold()

        alone: list[tuple[Grounding, Candidate]] = []
        for g in groundings:
            # What a person or the dictionary said of a gene stands.
            genes = [c for c in g.candidates if c.ontology == "ncbigene" and c.prior is None]
            ours = {twin(c): c for c in reversed(genes) if gene_species_of(c.label) == species}
            for c in genes:
                if gene_species_of(c.label) == species:
                    continue
                if silent and symbol_and_name(c.label)[0] in (g.mention.text, g.mention.query):
                    continue  # 'Hoxa1' is how the mouse gene is written
                if (mine := ours.get(twin(c))) is not None:
                    mine.score = max(mine.score, round(c.score + ABOVE_TWIN, 4))
                elif not silent and c is g.candidates[0] and self._lexical(c, self._wordings(g.mention)) >= NAMED:
                    alone.append((g, c))
            g.candidates.sort(key=lambda c: -c.score)
        found, why = await self.sources.counterparts([c.curie for _, c in alone], own) if alone else ({}, "")
        limit = int(self.store.config.get("candidates_per_mention", 8))
        for g, c in alone:
            if why and c.curie not in found:
                self._not_paired(g, f"the {species} gene that pairs with {c.curie} was not looked up", why)
            for pair in found.get(c.curie, [])[:1]:
                have = next((x for x in g.candidates if x.curie == pair.gene), None)
                if have is None:
                    try:
                        have = await self.genes.get(pair.gene)
                    except Exception as exc:  # the other species' gene is still offered
                        self._not_paired(g, f"the {species} gene {pair.gene} was not read", type(exc).__name__)
                        have = None
                    if have is None:
                        continue
                    have = have.model_copy(update={"source": pair.source, "score": 0.0})
                    g.candidates.append(have)
                if have.prior is None:
                    have.score = max(have.score, round(c.score + ABOVE_TWIN, 4))
            g.candidates.sort(key=lambda c: -c.score)
            g.candidates = self._shortest(g.candidates, limit)

    @staticmethod
    def _not_paired(g: Grounding, what: str, why: str) -> None:
        g.helper_notes.append(f"{what} ({why})")
        g._failed = list(dict.fromkeys([*g._failed, ("ncbi_orthologs", "counterparts", why)]))

    @staticmethod
    def _shortest(ranked: list[Candidate], limit: int) -> list[Candidate]:
        """The best few, and never without a dictionary hit for this phrase."""
        return ranked[:limit] + [c for c in ranked[limit:] if c.prior in ("confirmed", "learned")]

    async def _mark_counterparts(self, groundings: list[Grounding], about: TextSpecies, lines: set[int]) -> None:
        """When the only species these concepts are about are ones genes are not searched in, mark the genes
        offered that the orthology source pairs with a gene of that species. Beside a searched species (rats and
        mice, or rat hepatocytes and HepG2 cells) nothing is marked: the gene may then be the text's own."""
        gene_species = str(self.store.config.get("gene_species", "human,mouse"))
        missing = not_searched(about.named, gene_species)
        if not missing or any(is_searched(t, gene_species) for t in {*about.named, *lines}):
            return
        marked: list[tuple[Grounding, Candidate]] = []
        for g in groundings:
            m = g.mention
            genes = [
                c
                for c in g.candidates
                if c.ontology == "ncbigene"
                and c.prior != "rejected"
                and (species := gene_species_of(c.label))
                and not about.shows(species)
            ]
            # The genes the phrase names, all of them: which one the text means is the model's to judge.
            by_name = [c for c in genes if self._lexical(c, self._wordings(m)) >= NAMED]
            first_of_each = {gene_species_of(c.label): c for c in reversed(genes)}
            marked += [(g, c) for c in (by_name or list(first_of_each.values()))[:6]]
        found, why = await self.sources.counterparts([c.curie for _, c in marked], [s.taxon for s in missing])
        for g, c in marked:
            c.counterpart_of = found.get(c.curie, [])
            if why and c.curie not in found:
                self._not_paired(g, f"whether {c.curie} is the counterpart of the text's gene was not checked", why)

    async def ground(self, mention: Mention, ontologies: list[str] | None = None) -> Grounding:
        cfg = self.store.config
        ontos = [o.lower() for o in (ontologies or self.store.ontologies_for(mention.kind))]
        queries = list(
            dict.fromkeys(q for q in [mention.query, mention.text, *mention.alt_queries] if q and q.strip())
        )[:4]

        tasks, labels, asked = [], [], []
        ols_ontos = self.sources.in_ols(ontos)
        if ols_ontos:
            tasks += [self.ols.search(q, ols_ontos, rows=10) for q in queries]
            labels += [f"'{q}' in {','.join(ols_ontos)}" for q in queries]
            asked += ["ols"] * len(queries)
        if "ncbigene" in ontos:
            tasks += [self.genes.search(q, species=cfg.get("gene_species", "human,mouse")) for q in queries[:2]]
            labels += [f"'{q}' in genes" for q in queries[:2]]
            asked += ["mygene"] * len(queries[:2])
        core = len(tasks)
        helper_ids: list[str] = []
        unanswered: list[str] = []
        failed: list[tuple[str, str, str]] = []
        # Outside helpers (sources.yaml) for this kind, keeping only IDs this kind may use.
        allowed: list[set[str]] = []
        for spec in self.sources.helpers_for(mention.kind):
            adapter = self.sources.adapter(spec.id)
            if adapter is None:
                continue
            for q in queries[:2]:
                tasks.append(adapter.search(q, mention.kind, limit=5))
                labels.append(f"'{q}' via {spec.id}")
                helper_ids.append(spec.id)
                allowed.append(set(ontos) | {o.lower() for o in spec.own_ids})
        results = await asyncio.gather(*tasks, return_exceptions=True)

        merged: dict[str, Candidate] = {}
        hits: dict[str, int] = {}
        warnings: list[str] = []
        helper_notes: list[str] = []
        for n, (label, res) in enumerate(zip(labels, results, strict=False)):
            if isinstance(res, BaseException):
                msg = f"search {label} failed ({type(res).__name__}: {str(res)[:120]})"
                if n < core:  # a failed core lookup must not look like "no such term"
                    warnings.append(msg + "; results may be incomplete")
                    failed.append((asked[n], "search", f"{type(res).__name__}: {str(res)[:120]}"))
                else:
                    helper_notes.append(msg)
                    unanswered.append(helper_ids[n - core])
                    failed.append((helper_ids[n - core], "helper search", type(res).__name__))
                continue
            if isinstance(res, Partial):  # a helper's: what it did find is used, and the rest is said
                helper_notes.append(f"search {label} was answered in part ({res.why[:160]})")
                unanswered.append(helper_ids[n - core])
                failed.append((helper_ids[n - core], "helper search", "SourceError"))
            keep = allowed[n - core] if n >= core else None
            seen_here: set[str] = set()
            for c in res:
                if keep is not None and c.ontology.lower() not in keep:
                    continue
                if c.curie in seen_here:
                    continue
                seen_here.add(c.curie)
                hits[c.curie] = hits.get(c.curie, 0) + 1
                self._merge(merged, c)

        norm_queries = self._wordings(mention, queries)
        for curie, c in merged.items():
            # The source's own rank counts half: how well the name matches decides between close candidates
            # (an exact synonym beats a partial label match ranked above it; BC5CDR showed salts winning).
            c.score = round(
                RANK_WEIGHT * c.score + self._fit(c, norm_queries, ontos) + 0.1 * min(hits[curie] - 1, 4), 4
            )

        named = max((self._lexical(c, norm_queries) for c in merged.values()), default=0.0) >= NAMED
        if ols_ontos and not named and mention.kind not in NO_SHORTER:
            shorter_failed = await self._add_shorter(mention, queries, ols_ontos, ontos, merged)
            helper_notes += shorter_failed
            unanswered += ["ols (shorter phrases)"] if shorter_failed else []
            failed += [("ols", "shorter-phrase search", "")] if shorter_failed else []

        self._put_abbreviation_below(mention, queries, merged)
        await self._apply_priors(mention, merged, norm_queries, ontos)

        ranked = sorted(merged.values(), key=lambda c: -c.score)
        limit = int(cfg.get("candidates_per_mention", 8))
        top = self._shortest(ranked, limit)
        found = Grounding(mention=mention, candidates=top, warnings=warnings, helper_notes=helper_notes)
        found._unanswered = list(dict.fromkeys(unanswered))
        found._failed = list(dict.fromkeys(failed))
        return found

    def _put_abbreviation_below(self, mention: Mention, queries: list[str], merged: dict[str, Candidate]) -> None:
        """When the full wording names a candidate, the ones that only an abbreviation names go below it: POLDIP2
        for 'p38' searched as 'MAPK14'. The wording is the better witness of what is meant. When it names none,
        the abbreviation is all there is, and counts in full."""
        if mention.kind in NAMED_SHORT:
            return
        short = {normalize(q) for q in queries if is_abbreviation(q)}
        if normalize(mention.query or "") != normalize(mention.text):
            short.discard(normalize(mention.query or ""))  # what to search for, said instead of the text's words
        full = {normalize(q) for q in queries} - short
        # A gene's official symbol, given as another wording for the text's abbreviation, is no abbreviation.
        symbols = {normalize(q) for q in queries} - {normalize(mention.text)}

        def own(c: Candidate) -> tuple[str, str]:  # 'IL6 (human): interleukin 6'
            symbol, _, name = c.label.partition(":") if c.ontology == "ncbigene" else ("", "", "")
            return normalize(symbol.split("(")[0]), normalize(name)

        def named_by(c: Candidate, phrases: set[str]) -> bool:
            return bool(({*own(c)} - {""}) & phrases) or self._lexical(c, phrases) >= NAMED

        by_wording = {curie for curie, c in merged.items() if named_by(c, full) or own(c)[0] in symbols - {""}}
        best = max((merged[curie].score for curie in by_wording), default=None)
        if not short or best is None:
            return
        others = [c for curie, c in merged.items() if curie not in by_wording and named_by(c, short)]
        over = max((c.score for c in others), default=0.0) - (best - BELOW_WORDING)
        if over > 0:  # all by the same amount: their own order is kept
            for c in others:
                c.score = round(c.score - over, 4)

    async def _add_shorter(
        self, mention: Mention, queries: list[str], ols_ontos: list[str], ontos: list[str], merged: dict[str, Candidate]
    ) -> list[str]:
        """No term is named by the whole phrase, so look for one named by its end: 'hepatocyte' for 'primary
        rat hepatocytes', 'blood' for 'human peripheral blood'. Only an exact label or synonym counts, and only
        the longest form that has one is used. Such a term is broader than the phrase and is marked `matched_as`.

        The model is asked for search strings, but must not be relied on to offer the bare head word."""
        forms = list(dict.fromkeys(f for q in (mention.query, mention.text) if q for f in shorter_forms(q)))
        forms = sorted((f for f in forms if f not in queries), key=lambda f: -len(f.split()))[:6]
        if not forms:
            return []
        results = await asyncio.gather(*(self.ols.search(f, ols_ontos, rows=5) for f in forms), return_exceptions=True)
        notes: list[str] = []
        for form, res in zip(forms, results, strict=True):
            if isinstance(res, BaseException):
                notes.append(f"search '{form}' (a shorter form) failed ({type(res).__name__})")
                continue
            named = [c for c in res if self._lexical(c, {normalize(form)}) >= NAMED]
            if not named:
                continue
            for c in named:
                c.matched_as = form
                c.score = round(RANK_WEIGHT * c.score + SHORTER_FIT + self._onto_bonus(c, ontos), 4)
                have = merged.get(c.curie)
                if have is None or have.score < c.score:
                    merged[c.curie] = c.model_copy()
            break
        return notes

    @staticmethod
    def _merge(merged: dict[str, Candidate], c: Candidate) -> None:
        """Same ID from several sources: keep the best score, fill gaps, and record who agreed."""
        have = merged.get(c.curie)
        if have is None:
            merged[c.curie] = c.model_copy()
            return
        have.score = max(have.score, c.score)
        have.label = have.label or c.label
        have.definition = have.definition or c.definition
        have.synonyms = list(dict.fromkeys([*have.synonyms, *c.synonyms]))[:16]
        have.xrefs = list(dict.fromkeys([*have.xrefs, *c.xrefs]))[:24]
        sources = have.source.split(",")
        if c.source not in sources:
            have.source = ",".join([*sources, c.source])

    @staticmethod
    def _wordings(mention: Mention, queries: list[str] | None = None) -> set[str]:
        """What a phrase was searched as, to compare names with. Of a gene also the names a slash joins."""
        said = queries if queries is not None else [mention.query, mention.text, *mention.alt_queries]
        said = [q for q in said if q and q.strip()]
        if mention.kind != "gene":
            return {normalize(q) for q in said}
        names = [x for q in said for x in (q, *parts(q))]
        return {normalize(way) for x in names for way in (spelled(x), apart(x))}

    @staticmethod
    def _lexical(c: Candidate, norm_queries: set[str]) -> float:
        """How well a candidate's label or synonyms match the searched wording, 0 to 1."""
        if c.ontology == "ncbigene":
            return likeness(c.label, c.synonyms, norm_queries)
        label_n = normalize(c.label)
        if c.ontology in ("clo", "cellosaurus"):
            # One cell line is written many ways: 'Hep-G2', 'Hep G2 cell', 'HepG2 cells'.
            wanted = {_line_key(q) for q in norm_queries}
            if _line_key(label_n) in wanted:
                return 1.0
            if any(_line_key(normalize(s)) in wanted for s in c.synonyms):
                return 0.7
        if label_n in norm_queries:
            return 1.0
        if any(normalize(s) in norm_queries for s in c.synonyms):
            return 0.7
        if any(_same_spelling(n, q) for n in (label_n, *map(normalize, c.synonyms)) for q in norm_queries):
            return 0.65  # a spelling variant: indometacin / indomethacin, aciclovir / acyclovir
        return 0.5 * max((jaccard(label_n, q) for q in norm_queries), default=0.0)

    @staticmethod
    def _onto_bonus(c: Candidate, ontos: list[str]) -> float:
        if c.ontology not in ontos:
            return 0.0
        return 0.15 * (len(ontos) - ontos.index(c.ontology)) / len(ontos)

    @classmethod
    def _fit(cls, c: Candidate, norm_queries: set[str], ontos: list[str]) -> float:
        """How well a candidate's label/synonyms match the searched wording, plus ontology preference."""
        return cls._lexical(c, norm_queries) + cls._onto_bonus(c, ontos)

    async def _apply_priors(
        self, mention: Mention, merged: dict[str, Candidate], norm_queries: set[str], ontos: list[str]
    ) -> None:
        """Nudge candidates using the learning dictionary.

        confirmed: strong boost (and pulled in even if search missed it)
        learned:   boost (large for identical wording, small for similar) that grows with use (also pulled in)
        rejected:  penalty
        """
        entries = self.store.entries_for_phrase(mention.text, mention.kind)
        if normalize(mention.query) != normalize(mention.text):
            entries += self.store.entries_for_phrase(mention.query, mention.kind)
        seen: set[tuple[str, str]] = set()
        for e in entries:
            if (e.curie, e.status) in seen or not holds_elsewhere(e):
                continue
            seen.add((e.curie, e.status))
            if e.status == "rejected":
                if e.curie in merged:
                    c = merged[e.curie]
                    c.score = round(c.score - REJECT_PENALTY, 4)
                    c.prior, c.prior_note = "rejected", e.note or f"a curator rejected this for '{e.phrase}'"
                continue
            if e.curie not in merged:
                try:
                    term = await self.sources.resolve(e.curie)
                except Exception:
                    term = None
                if term is not None and getattr(term, "obsolete", False):
                    continue
                merged[e.curie] = Candidate(
                    curie=e.curie,
                    label=(term.label if term else e.label) or e.curie,
                    ontology=(term.ontology if term else e.curie.split(":")[0].lower()),
                    definition=term.definition if term else "",
                    synonyms=term.synonyms if term else [],
                    xrefs=term.xrefs if term else [],
                    source="dictionary",
                )
                # Search missed it, but it still earns credit for how well its names fit the wording.
                merged[e.curie].score = round(self._fit(merged[e.curie], norm_queries, ontos), 4)
            c = merged[e.curie]
            if e.status == "confirmed":
                c.score = round(c.score + CONFIRMED_BOOST + 0.2 * min(e.count, 3), 4)
                if c.prior != "rejected":
                    c.prior = "confirmed"
                    c.prior_note = e.note or f"confirmed by a curator for '{e.phrase}'"
            elif c.prior is None:  # learned
                # The same wording seen before counts for much more than a merely similar one.
                exact = normalize(e.phrase) in {normalize(mention.text), normalize(mention.query)}
                boost = LEARNED_EXACT_BOOST if exact else LEARNED_BOOST
                c.score = round(c.score + boost + 0.1 * min(e.count, 5), 4)
                c.prior = "learned"
                c.prior_note = e.note or f"learned from use for '{e.phrase}' ({e.count}x, not yet confirmed)"
