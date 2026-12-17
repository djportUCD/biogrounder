"""Data shapes shared by the pipeline, the MCP server and the REST API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, computed_field

# Entity kinds are a small, fixed vocabulary of *categories*; which ontologies each kind is
# searched in lives in knowledge/config.yaml so it can be edited without touching code.
EntityKind = Literal[
    "disease",
    "phenotype",
    "biological_process",
    "molecular_function",
    "cellular_component",
    "pathway",
    "anatomy",
    "cell_type",
    "cell_line",
    "chemical",
    "gene",
    "organism",
    "assay",
    "medical_action",
    "genotype",
    "chromosome",
    "other",
]

MatchType = Literal["exact", "broader", "narrower", "related", "none"]
# What the ID check found (the same statuses OntoGPT's term validation uses, in lower case):
#   valid       the ID exists and is current
#   replaced    the chosen ID was obsolete; its official replacement was used instead
#   obsolete    the ID is obsolete and has no single replacement (kept, flagged for review)
#   unverified  the ontology service did not answer; the search hit was trusted
IdCheck = Literal["valid", "replaced", "obsolete", "unverified"]
# Where the text supports the chosen term (checked word for word, no model involved):
#   label    the term's own label appears in the text
#   synonym  one of its synonyms appears
#   quote      neither does, but the evidence quote the model gave is really in the text
#   annotator  an outside text annotator (PubTator, BioPortal) found the same ID in the text
#   mention    only the words it was chosen for are in the text ('mice' for Mus musculus)
#   implied    an implied concept: not named in the text, by design
#   none       nothing found in the text: neither the words, the term's names nor the model's quote
TextSupport = Literal["label", "synonym", "quote", "annotator", "abbreviation", "mention", "implied", "none"]
# What reading a chosen term back from its ontology definition says of it, against the text.
SupportRelation = Literal["exact", "broader", "narrower", "related", "unsupported"]


# ---------------------------------------------------------------- LLM step 1: reading
class Mention(BaseModel):
    """A concept found in the text, or implied by it."""

    text: str = Field(description="The words as they appear in the text (or a short phrase for an implied concept).")
    kind: EntityKind
    query: str = Field(description="Best search string for an ontology lookup: expanded, no abbreviations.")
    alt_queries: list[str] = Field(default_factory=list, description="Up to 3 synonyms or rephrasings to also search.")
    evidence: str = Field(default="", description="Short quote from the text that supports this concept.")
    implied: bool = Field(default=False, description="True if the concept is inferred rather than named in the text.")


class Relation(BaseModel):
    """A connection point: subject -predicate-> object."""

    subject: str
    predicate: str
    object: str
    evidence: str = ""


class SaidSource(BaseModel):
    """An organism the method's own cells, tissue or other biological material come from, as the text says it."""

    organism: str = Field(
        default="",
        description="The organism as the text names it: mouse, human, rat, bovine, zebrafish. Empty for a cell "
        "line whose species the text does not say: BioGrounder takes it from the line's record.",
    )
    quote: str = Field(
        description="The words of the text that say so, copied exactly: 'cells isolated from mouse liver', "
        "'murine fibroblasts', 'human donors', 'the zebrafish embryo test', or a cell line's name ('A549 cells')."
    )


FailedStep = Literal[
    "search",
    "helper search",
    "shorter-phrase search",
    "counterparts",
    "id check",
    "kind check",
    "equivalent IDs",
    "codes and links",
    "curated links",
    "ID in text",
    "source organism",
    "text annotator",
    "text scan",
    "literature connections",
]


class FailedLookup(BaseModel):
    """An outside lookup that got no answer, so something may be missing from the run."""

    source: str = Field(
        description="The service that did not answer, by its ID in `biogrounder sources`: ols, mygene, monarch, "
        "pubtator, ..."
    )
    step: FailedStep = Field(description="What it was asked for.")
    about: str = Field(default="", description="The phrase, ID or text it was asked about.")
    error: str = Field(default="", description="What went wrong.")
    missing: str = Field(default="", description="What may be missing from the run because of it.")
    redo: Literal["retry", "analyze again"] = Field(
        description="retry: `biogrounder retry` (retry_failed_lookups) asks again, without the model. analyze "
        "again: a search the model chose from; only a new analysis can use its answer."
    )


class SourceOrganism(SaidSource):
    """Where a method's biological material comes from, with the organism's NCBITaxon ID."""

    basis: Literal["stated", "cell line"] = Field(
        default="stated",
        description="stated: the text names the organism in `quote`. cell line: the method uses a cell line the text "
        "names in `quote`, and the species is the one its Cellosaurus record gives.",
    )
    curie: str | None = Field(default=None, description="Its NCBITaxon ID, when one names it.")
    label: str | None = None
    quote_in_text: bool = Field(
        default=True,
        description="Whether `quote` is in the text word for word. A quote may join several spans with an "
        "ellipsis ('cells from … mice'): each must be there.",
    )
    spans_not_in_text: list[str] = Field(
        default_factory=list, description="The spans of `quote` that are not in the text, when some are."
    )
    cell_line: str | None = Field(default=None, description="The cell line's ID, for basis 'cell line'.")


SOURCE_RULE = (
    "What the method's own biological material comes from: the organisms its cells, tissue, organs or blood are "
    "taken from, the animals the method itself uses (zebrafish embryos, ob/ob mice), and the named cell lines it "
    "uses, each with the words of the text that say so. Not an organism or cell line the method replaces, is "
    "compared with or is meant to predict for, and not one only a reagent (an antibody, a serum) comes from: "
    "'replaces the mouse test', 'replaces the A549 assay' and 'anti-mouse IgG' name no source, while 'cells from "
    "mouse liver', 'murine fibroblasts' and 'A549 cells were exposed' do. Empty when the text does not say."
)


class Reading(BaseModel):
    """What the brain understood from the text before looking anything up."""

    summary: str = Field(description="One or two sentences: what this is.")
    function: str = Field(description="What it does (the biological function or role).")
    mechanism: str = Field(description="How it does it (molecular / cellular mechanism).")
    why: str = Field(description="Why it does it, or why it matters (biological purpose, consequence of loss).")
    mentions: list[Mention]
    relations: list[Relation] = Field(default_factory=list)
    source_organisms: list[SaidSource] | None = Field(default=None, description=SOURCE_RULE)


# ---------------------------------------------------------------- grounding
class Counterpart(BaseModel):
    """The gene of the text's own species that a gene of a searched species is the recorded orthologue of."""

    species: str = Field(description="The text's species, e.g. 'Rattus norvegicus'.")
    taxon: str = Field(description="Its NCBITaxon ID.")
    gene: str = Field(description="The text's species' own gene, as an NCBIGene ID.")
    symbol: str = ""
    source: str = Field(default="ncbi_orthologs", description="The published orthology source that pairs the two.")


class Candidate(BaseModel):
    curie: str
    label: str
    ontology: str
    definition: str = ""
    synonyms: list[str] = Field(default_factory=list)
    xrefs: list[str] = Field(default_factory=list)
    score: float = 0.0
    prior: Literal["confirmed", "learned", "rejected"] | None = None
    prior_note: str = ""
    source: str = "ols"
    matched_as: str = Field(
        default="",
        description="Set when the whole phrase found nothing and a shorter form of it found this term "
        "('hepatocytes' for 'primary rat hepatocytes'): the shorter form. The term is then broader than the phrase.",
    )
    by_gene: str = Field(
        default="",
        description="Set on a disease no search found by its name, when the phrase names a gene ('SLC6A1-related "
        "epilepsy') that Monarch records as a cause of it: the gene's symbol.",
    )
    counterpart_of: list[Counterpart] = Field(
        default_factory=list,
        description="Set on a gene when the text names a species genes are not searched in: the gene of that "
        "species this one is the recorded orthologue of. When this is the gene the text means, choose it.",
    )


class Grounding(BaseModel):
    mention: Mention
    candidates: list[Candidate]
    warnings: list[str] = Field(
        default_factory=list, description="Lookups that failed; empty means the search was complete."
    )
    helper_notes: list[str] = Field(
        default_factory=list,
        description="Outside helpers that could not answer (does not flag the run: the core search still ran).",
    )
    _unanswered: list[str] = PrivateAttr(default_factory=list)  # the IDs of those helpers, for the run's notes
    _failed: list[tuple[str, str, str]] = PrivateAttr(default_factory=list)  # (source, step, error) of each


class Hint(BaseModel):
    """A term an outside text annotator found in the text: a cross-check on the reading step."""

    text: str
    curie: str
    label: str = ""
    source: str = ""
    start: int | None = None
    end: int | None = None


# ---------------------------------------------------------------- LLM step 2: choosing
class Decision(BaseModel):
    mention_index: int = Field(description="Index into the numbered mention list.")
    curie: str | None = Field(
        description="Chosen candidate CURIE, copied exactly from that mention's candidate list; null if none fits."
    )
    match_type: MatchType
    confidence: float = Field(description="0.0 to 1.0")
    rationale: str


class Adjudication(BaseModel):
    decisions: list[Decision]
    notes: str = ""


# ---------------------------------------------------------------- results
class ListedPhrase(BaseModel):
    """A phrase listed under another phrase's annotation because both were given the same ID, as it was
    itself chosen: the annotation's own match type, confidence and support are those of the phrase it is
    named for."""

    mention: str
    match_type: MatchType = "none"
    implied: bool = False
    confidence: float = 0.0
    text_support: TextSupport | None = None
    rationale: str = ""
    evidence: str = ""


class Annotation(BaseModel):
    mention: str
    other_mentions: list[str] = Field(
        default_factory=list,
        description="Other words in the same text that were grounded to this same ID. Each is learned and confirmed as a phrase of its own.",
    )
    kind: EntityKind
    implied: bool = False
    curie: str | None = None
    label: str | None = None
    label_given: str | None = Field(
        default=None, description="The label the calling AI gave with the ID, checked against the term's names."
    )
    ontology: str | None = None
    match_type: MatchType = "none"
    confidence: float = 0.0
    rationale: str = ""
    evidence: str = ""
    xrefs: list[str] = Field(
        default_factory=list, description="Equivalent IDs in other ontologies (e.g. MONDO -> DOID)."
    )
    codes: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Medical codes and other identifiers for this term, by system (OMIM, ICD-10-CM, MeSH, UMLS, SNOMED CT, ...).",
    )
    related: list[dict] = Field(
        default_factory=list,
        description="Linked terms from the Monarch Initiative knowledge graph: the MONDO diseases a gene "
        "causes, or the genes that cause a disease. Each: relation, id, label, source. From genesets: the GO terms "
        "core to the curated gene sets of a disease, cell type, phenotype or chemical. For a cell line, its "
        "origin from Cellosaurus: species of origin, derived from (with `site`, the record's own words, and "
        "`site_type`: 'Metastatic' means the line grew from a metastasis found there, not from that tissue) "
        "and disease of the donor.",
    )
    counterpart_of: list[Counterpart] = Field(
        default_factory=list,
        description="Set when the chosen gene is not the text's own gene but its counterpart in another species: "
        "the text names a species genes are not searched in (gene_species in config.yaml), and this is that "
        "species' gene, paired with the chosen one by a published orthology source. Empty: not a counterpart, or "
        "not confirmed as one (a note then says so).",
    )
    other_counterparts: list[Counterpart] = Field(
        default_factory=list,
        description="The text's own gene in the other species genes are searched in: each is as much its "
        "counterpart as the one chosen (which of them a model picks means nothing).",
    )
    alternatives: list[str] = Field(default_factory=list, description="Other plausible CURIEs considered.")
    sources: list[str] = Field(default_factory=list, description="Which services offered the chosen ID.")
    id_check: IdCheck | None = Field(
        default=None, description="Whether the ID exists and is current: valid, replaced, obsolete or unverified."
    )
    text_support: TextSupport | None = Field(
        default=None,
        description="Where the text supports the term, checked word for word: its label, a synonym, the quoted "
        "evidence, an outside annotator that found the same ID, a short abbreviation only (which may stand for "
        "something else), the mention only (the words it was chosen for "
        "are in the text, the term's own names are not), implied (not named, by design) or none.",
    )
    other_mention_choices: list[ListedPhrase] = Field(
        default_factory=list,
        description="How each phrase in other_mentions was itself chosen. Each is learned, or not, by these "
        "values, and a correction that gives one an annotation of its own shows it with them.",
    )
    model_confidence: float | None = Field(
        default=None,
        description="The model's own confidence, kept here when a failed backward check or an obsolete ID "
        "lowered `confidence`.",
    )
    backward_check: SupportRelation | None = Field(
        default=None,
        description="For a term the text does not name: what a second, independent look said, reading the term "
        "back from its ontology definition without the reasoning that chose it. exact or broader stand; "
        "narrower, related or unsupported send the run to review. Empty when the term is named in the text "
        "(nothing to check) or no server-side model ran the check.",
    )

    # Set while a run is made, not saved: the gene is not of the text's species, so the phrase is not learned.
    _of_another_species: bool = PrivateAttr(default=False)


class AnalysisResult(BaseModel):
    run_id: str
    created: str
    text: str
    summary: str = ""
    function: str = ""
    mechanism: str = ""
    why: str = ""
    relations: list[Relation] = Field(default_factory=list)
    annotations: list[Annotation] = Field(default_factory=list)
    status: Literal["needs_review", "unfinished", "auto", "reviewed"] = "auto"
    awaiting_check: list[str] | None = Field(
        default=None,
        description="In an analysis the calling AI made: the chosen IDs the text does not name that have not been "
        "checked a second time. The run is 'unfinished' until each has its verdict (record_check). None: not asked "
        "for (a server-side model checked them itself, or the run is from before 0.3.12).",
    )
    review_reasons: list[str] = Field(default_factory=list)
    notes: list[str] = Field(
        default_factory=list,
        description="Worth knowing, but not a reason for review: phrases left ungrounded, duplicates merged, "
        "a gene shown for another species than the text's.",
    )
    incomplete: bool = Field(
        default=False,
        description="A main search, an ID check or the lookup of an ID written in the text got no answer, so an "
        "ID may be missing or not the best one. See failed_lookups for what a retry can redo.",
    )
    failed_lookups: list[FailedLookup] | None = Field(
        default=None,
        description="Each outside lookup that got no answer: the source, what it was for, and whether a retry "
        "can redo it without the model. Empty when every source answered. None in a run from before 0.3.8, "
        "whose notes alone say what failed.",
    )
    brain: str = ""
    biogrounder_version: str = Field(default="", description="The version that made this run; empty before 0.3.7.")
    knowledge_fingerprint: dict[str, str] = Field(
        default_factory=dict,
        description="A fingerprint of each part of the knowledge the run was made with. A part that differs from "
        "what `status` shows has changed since.",
    )
    structured_output: str = Field(
        default="",
        description="How the server-side model was asked for structured answers: json_schema, json_object or prompt.",
    )
    model_served: str = Field(
        default="", description="The model name the server put in its answers (the checkpoint behind an alias)."
    )
    timings: dict[str, float] = Field(
        default_factory=dict,
        description="Seconds per step of a server-side analysis: read and choose (the two model calls), retrieve "
        "(candidate search), verify (ID checks and codes), then connect (literature) and scan_wait (the slow "
        "text scan) side by side, and total.",
    )
    examples_used: list[str] = Field(default_factory=list)
    learned: list[str] = Field(default_factory=list, description="Dictionary entries added or reinforced by this run.")
    identifiers_in_text: list[dict] = Field(
        default_factory=list,
        description="IDs and codes already written in the text (OMIM, rsID, ICD, CAS, ...), and what each refers to.",
    )
    outside_annotations: list[dict] = Field(
        default_factory=list, description="Terms outside text annotators (BioPortal, PubTator) found in the text."
    )
    possibly_missed: list[dict] = Field(
        default_factory=list, description="Outside annotations whose IDs are not among the chosen terms: worth a look."
    )
    source_organisms: list[SourceOrganism] | None = Field(
        default=None,
        description="Where the method's own cells, tissue or other material come from, each with the words that "
        "say so. Empty: the text does not say. None: not judged (a run from before 0.3.7, or a reading that did "
        "not give it). See source_organism.",
    )
    literature_connections: list[dict] = Field(
        default_factory=list,
        description="How the grounded genes/diseases/chemicals, and rs numbers written in the text, are connected "
        "in PubMed (PubTator3), with paper counts.",
    )
    variant_links: list[dict] = Field(
        default_factory=list,
        description="For each rs number written in the text, the diseases and chemicals PubMed links it to most "
        "(PubTator3). The text need not name them: they are background, not findings of the text.",
    )

    @computed_field(description="The sources that did not answer, each named once: failed_lookups in brief.")
    @property
    def failed_sources(self) -> list[str]:
        return sorted({f.source for f in self.failed_lookups or []})

    @computed_field
    @property
    def source_organism(self) -> Literal["stated", "from a cell line", "not stated", "not judged"]:
        """In one word, what is known of where the method's material comes from."""
        if self.source_organisms is None:
            return "not judged"
        bases = {s.basis for s in self.source_organisms}
        return "stated" if "stated" in bases else "from a cell line" if bases else "not stated"

    def references(self) -> dict[str, list[dict]]:
        """The answer to 'what does this description refer to?', grouped by category."""
        groups = {
            "diseases": {"disease"},
            "phenotypes": {"phenotype"},
            "genes": {"gene"},
            "functions and processes": {"molecular_function", "biological_process"},
            "pathways": {"pathway"},
            "cell locations": {"cellular_component"},
            "tissues and anatomy": {"anatomy"},
            "cell types": {"cell_type"},
            "cell lines": {"cell_line"},
            "chemicals": {"chemical"},
            "organisms": {"organism"},
            "assays and methods": {"assay"},
            "treatments and medical actions": {"medical_action"},
            "genotypes and zygosity": {"genotype"},
            "chromosomes and bands": {"chromosome"},
            "other": {"other"},
        }
        out: dict[str, list[dict]] = {}
        for a in self.annotations:
            if not a.curie:
                continue
            cat = next((g for g, kinds in groups.items() if a.kind in kinds), "other")
            entry = {
                "mention": a.mention,
                "id": a.curie,
                "label": a.label,
                "implied": a.implied,
                "equivalents": a.xrefs,
                "codes": a.codes,
                "confidence": a.confidence,
            }
            if a.curie in (self.awaiting_check or []):
                entry["unchecked"] = True
            if a.other_mentions:  # other words of the text that mean this same term
                entry["other_mentions"] = a.other_mentions
            if a.related:
                entry["related"] = a.related
            if a.counterpart_of:  # not the text's own gene: its counterpart in a species that is searched
                entry["counterpart_of"] = [c.model_dump() for c in a.counterpart_of]
                if a.other_counterparts:
                    entry["other_counterparts"] = [c.model_dump() for c in a.other_counterparts]
            out.setdefault(cat, []).append(entry)
        if self.source_organisms is not None:
            out["source organism"] = [
                s.model_dump(exclude={"quote_in_text", "spans_not_in_text"} if s.quote_in_text else set())
                for s in self.source_organisms
            ] or [{"organism": "not stated"}]
        if self.identifiers_in_text:
            out["identifiers written in the text"] = [
                {"found": i["found"], "system": i["system"], "refers_to": i.get("refers_to")}
                | {k: i[k] for k in ("note", "warnings") if i.get(k)}
                for i in self.identifiers_in_text
            ]
        return out


# ---------------------------------------------------------------- checking an answer backward
class SupportVerdict(BaseModel):
    """Read one chosen term back (its label, definition, synonyms, parents) and say whether the text supports it."""

    curie: str = Field(description="The term being checked, copied exactly.")
    relation: SupportRelation = Field(
        description="How the term relates to what the text says: exact; broader or narrower than what the text "
        "means; related but a different concept; or unsupported (the text does not say this)."
    )
    evidence_span: str = Field(
        default="", description="The words in the text that support it, copied exactly; empty if none."
    )
    explanation: str = Field(description="One sentence: why.")


class SupportReport(BaseModel):
    verdicts: list[SupportVerdict]


# ---------------------------------------------------------------- learning store
class ExpectedAnnotation(BaseModel):
    """A term a good answer must contain."""

    mention: str
    curie: str
    label: str = ""
    kind: EntityKind | None = None
    acceptable: list[str] = Field(
        default_factory=list,
        description="Other IDs that count as finding this term just as well (a near-equivalent in another ontology, say).",
    )


class ForbiddenAnnotation(BaseModel):
    """Something a good answer must NOT contain: a wrong ID, or a phrase that must stay ungrounded."""

    curie: str | None = Field(
        default=None,
        description="An ID that would be wrong here (a look-alike, a sibling, the human term for a mouse text...).",
    )
    mention: str = Field(
        default="", description="A phrase that must not be grounded at all, e.g. a negated finding ('no seizures')."
    )
    reason: str = Field(default="", description="Why it is wrong. The model reads this.")


class Example(BaseModel):
    """A worked example: an input and what a good answer looks like. Stored as editable YAML."""

    id: str
    title: str
    text: str
    summary: str = ""
    function: str = ""
    mechanism: str = ""
    why: str = ""
    annotations: list[ExpectedAnnotation] = Field(default_factory=list)
    forbidden: list[ForbiddenAnnotation] = Field(
        default_factory=list,
        description="What must not be in the answer. An example with no annotations means nothing should be grounded.",
    )
    notes: str = ""
    tags: list[str] = Field(default_factory=list)


class Guideline(BaseModel):
    """A plain-language curation rule, e.g. 'prefer the most specific MONDO subtype the text supports'."""

    id: str
    text: str
    kinds: list[str] = Field(default_factory=list, description="Entity kinds it applies to; empty = all.")


DictionaryStatus = Literal["confirmed", "learned", "rejected"]
DictionarySource = Literal["curator", "usage", "ai"]


class DictionaryEntry(BaseModel):
    """One line of the learning dictionary: 'this phrase means (or does not mean) this ID'.

    status   confirmed - a person said so; strong prior
             learned   - picked up automatically while the MCP was being used; weak prior that
                         grows each time it recurs, until a person confirms or rejects it
             rejected  - a person said this phrase does NOT mean this ID; penalty
    source   curator (a person), usage (a confident analysis), ai (an AI added it with learn_term)

    Entries steer ranking and are shown to the brain as precedent; they never bypass the text.
    """

    phrase: str
    curie: str
    status: DictionaryStatus
    source: DictionarySource = "curator"
    kind: str | None = None
    label: str = ""
    note: str = ""
    count: int = 1
    updated: str = ""


class Correction(BaseModel):
    mention: str = Field(description="The mention text the correction is about.")
    correct_curie: str | None = Field(default=None, description="The right ID, if known.")
    wrong_curie: str | None = Field(default=None, description="The ID that was wrong, if any.")
    kind: EntityKind | None = None
    note: str = ""
