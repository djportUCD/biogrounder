"""Turn mentions into ranked ontology candidates, nudged by what curators have taught it.

Candidates come from the core search (OLS, MyGene) plus any outside helpers in sources.yaml that
cover the concept's kind. Agreement between sources raises a candidate's score; helpers can only
add IDs from ontologies the kind allows (or that they are the authority for, like Reactome).
"""

from __future__ import annotations

import asyncio

from .genes import GeneClient
from .knowledge import KnowledgeStore
from .models import Candidate, Grounding, Mention
from .ols import OLSClient
from .sources import SourceRegistry
from .textsim import jaccard, normalize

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


RANK_WEIGHT = 0.5  # weight of a source's own ranking against the name match (_fit)


class Grounder:
    def __init__(self, store: KnowledgeStore, ols: OLSClient, genes: GeneClient, sources: SourceRegistry):
        self.store = store
        self.ols = ols
        self.genes = genes
        self.sources = sources

    async def ground_many(self, mentions: list[Mention], ontologies: list[str] | None = None) -> list[Grounding]:
        return list(await asyncio.gather(*(self.ground(m, ontologies) for m in mentions)))

    async def ground(self, mention: Mention, ontologies: list[str] | None = None) -> Grounding:
        cfg = self.store.config
        ontos = [o.lower() for o in (ontologies or self.store.ontologies_for(mention.kind))]
        queries = list(
            dict.fromkeys(q for q in [mention.query, mention.text, *mention.alt_queries] if q and q.strip())
        )[:4]

        tasks, labels = [], []
        ols_ontos = [o for o in ontos if o != "ncbigene"]
        if ols_ontos:
            tasks += [self.ols.search(q, ols_ontos, rows=10) for q in queries]
            labels += [f"'{q}' in {','.join(ols_ontos)}" for q in queries]
        if "ncbigene" in ontos:
            tasks += [self.genes.search(q, species=cfg.get("gene_species", "human,mouse")) for q in queries[:2]]
            labels += [f"'{q}' in genes" for q in queries[:2]]
        core = len(tasks)
        # Outside helpers (sources.yaml) for this kind, keeping only IDs this kind may use.
        allowed: list[set[str]] = []
        for spec in self.sources.helpers_for(mention.kind):
            adapter = self.sources.adapter(spec.id)
            if adapter is None:
                continue
            for q in queries[:2]:
                tasks.append(adapter.search(q, mention.kind, limit=5))
                labels.append(f"'{q}' via {spec.id}")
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
                else:
                    helper_notes.append(msg)
                continue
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

        norm_queries = {normalize(q) for q in queries}
        for curie, c in merged.items():
            # The source's own rank counts half: how well the name matches decides between close candidates
            # (an exact synonym beats a partial label match ranked above it; BC5CDR showed salts winning).
            c.score = round(
                RANK_WEIGHT * c.score + self._fit(c, norm_queries, ontos) + 0.1 * min(hits[curie] - 1, 4), 4
            )

        await self._apply_priors(mention, merged, norm_queries, ontos)

        ranked = sorted(merged.values(), key=lambda c: -c.score)
        limit = int(cfg.get("candidates_per_mention", 8))
        top = ranked[:limit]
        # Never drop a dictionary hit for this phrase.
        top += [c for c in ranked[limit:] if c.prior in ("confirmed", "learned")]
        return Grounding(mention=mention, candidates=top, warnings=warnings, helper_notes=helper_notes)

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
    def _fit(c: Candidate, norm_queries: set[str], ontos: list[str]) -> float:
        """How well a candidate's label/synonyms match the searched wording, plus ontology preference."""
        label_n = normalize(c.label.split(":")[0] if c.ontology == "ncbigene" else c.label)
        if label_n in norm_queries:
            lexical = 1.0
        elif any(normalize(s) in norm_queries for s in c.synonyms):
            lexical = 0.7
        elif any(_same_spelling(n, q) for n in (label_n, *map(normalize, c.synonyms)) for q in norm_queries):
            lexical = 0.65  # a spelling variant: indometacin / indomethacin, aciclovir / acyclovir
        else:
            lexical = 0.5 * max((jaccard(label_n, q) for q in norm_queries), default=0.0)
        onto_bonus = 0.0
        if c.ontology in ontos:
            onto_bonus = 0.15 * (len(ontos) - ontos.index(c.ontology)) / len(ontos)
        return lexical + onto_bonus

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
            if (e.curie, e.status) in seen:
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
