"""MCP server. Two routes:

  analyze  - read a description, ground it, look terms up (read-only except for saving runs)
  refine   - teach the service: feedback, examples, guidelines, evaluation (writes knowledge/)

Set BIOGROUNDER_ROUTES=analyze to expose only the first route (e.g. on a shared public server).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__, checks
from .brain import BrainError
from .config import Settings
from .models import (
    Correction,
    EntityKind,
    Example,
    ExpectedAnnotation,
    ForbiddenAnnotation,
    MatchType,
    Mention,
    Relation,
    SaidSource,
    SupportVerdict,
)
from .outputs import (
    AskSourceOut,
    BenchmarkOut,
    CasesOut,
    CompleteOut,
    ConfirmOut,
    ConnectionsOut,
    ConsistencyOut,
    CrosswalkOut,
    DeletedOut,
    EntriesOut,
    EntryOut,
    EvaluateOut,
    ExampleOut,
    ExamplesOut,
    FeedbackOut,
    GroundOut,
    GuidelineOut,
    GuidelinesOut,
    IdentifyOut,
    KeyHelpOut,
    KgxOut,
    LearningContextOut,
    NeighboursOut,
    OmopOut,
    PhenopacketOut,
    ProposalOut,
    ProposalsOut,
    ReadTestOut,
    RecordCheckOut,
    ReferToOut,
    RemovedOut,
    RetryOut,
    RunOut,
    RunsOut,
    RunTestsOut,
    ScanManyOut,
    ScanOut,
    ScoreOut,
    ShareOut,
    SourceOut,
    SourcesOut,
    StatusOut,
    SuiteOut,
    SupportOut,
    TermOut,
    ValidateOut,
)
from .pipeline import BrainUnavailable, Engine
from .security import quiet_http_logs
from .sources import SourceError

INSTRUCTIONS = """THE QUESTION THIS SERVER ANSWERS: "What disease, function, gene, tissue, cell type, chemical, \
pathway, organism, assay, ontology term, medical code or ID does this description refer to?"
Start with what_does_this_refer_to(text). It returns the answer grouped by category, with verified IDs, \
medical codes (OMIM, ICD-10/11, MeSH, UMLS, SNOMED CT, Orphanet, ...), identifiers already written in the text, \
and how the findings connect in the literature (PubTator3). Without a server-side brain it hands you the \
context and the steps, and you do the reading.

BioGrounder reads a biological description (gene, protein, variant, mouse model, \
pathway, abstract) and returns what it is, what it does, how and why, plus the concepts grounded \
to live ontology IDs (MONDO, Disease Ontology, GO, HPO, MP, UBERON, CL, Cellosaurus cell lines, ChEBI, BAO/OBI assays, NCBI Gene, NCBI Taxonomy, Reactome).

ANALYZE route
- analyze_text: the whole pipeline in one call, when the server has its own model (status shows a brain other than client, and a model).
- If status says brain=client, YOU are the brain: call get_learning_context(text), read the text \
yourself (summary, function, mechanism, why, concepts incl. implied ones), call ground_terms with \
your concepts, choose IDs only from the returned candidates, then save with record_analysis.
- ground_terms / lookup_term / crosswalk_term work in both modes.

OUTSIDE HELP (a catalogue of outside APIs, knowledge/sources.yaml)
- ground_terms already asks the active helpers for each concept's kind (MyDisease, Monarch, MyChem, Reactome, NCBI Taxonomy, PubTator, ...). Candidates found by several sources are listed with all of them.
- list_sources: what each helper is good for, what it is not for, and whether it is active. Read it when a concept is hard to ground.
- ask_source: ask one helper directly ("what does PubTator call this gene?", "which Reactome pathway?").
- scan_text_with_sources: run the text annotators (PubTator, BioPortal) over the whole text as a cross-check. \
PubTator is a queue and can take 1-3 minutes: if the answer says status=running, call get_scan_result(scan_id) later. A text is queued once; scanning it again collects the same job.
- scan_many_texts(texts): before analyzing a batch, queue all its texts for the slow scan in one job (the wait is per job, not per text). Each text's result is then kept and found at once.
- complete_run_from_scan(run_id): when a saved run's notes say the slow text scan had not answered, take the finished scan into that run. No model is asked and the text is not analyzed again.
- retry_failed_lookups(run_id): when a saved run lists failed_lookups a retry can redo, ask those sources again. No model is asked.
- identify_ids: identifiers already written in a text (OMIM 219700, ICD-10 E84.0, rs113993960, CAS 60-18-4, \
ENSG..., HGNC:..., UniProt, MeSH, UMLS CUI, PMID) and what each refers to.
- find_literature_neighbours(curie, target_kind, relation): one hop out from one term, both ways (what treats \
this disease? which genes does this chemical affect?).
- find_literature_connections: how a run's genes, diseases, chemicals and variants (rs numbers) are connected in \
PubMed (treat, cause, associate, inhibit, ...), with paper counts and example papers. Mined text, not curated fact.
- Some helpers need an API key. NEVER ask the user to paste a key into the chat and never accept one: call request_api_key and pass on its instructions (the person runs a command in their own terminal).

PLUS: the learning dictionary (it learns while you use it)
- Every saved analysis adds its confident, exact, verified mappings of new phrasings to the \
dictionary as 'learned' entries; they rank higher next time and grow stronger each time they recur.
- learn_term: when you work out that a phrase means a specific ID (for example a lab's jargon), add it \
yourself. Not a short abbreviation, which means something else in another text: when a person tells you what one \
means, use refine_feedback (mention and correct_curie, no run_id). lookup_dictionary: see what it has learned for a phrase.
- Learned entries are hints until a person confirms or rejects them (refine route).

REFINE route (a person teaches it; nothing is hard-coded, everything is an editable file)
- refine_feedback: correct a run (right ID, wrong ID) -> confirmed / rejected dictionary entries.
- refine_list_dictionary(status='learned') + refine_review_entry: review what it learned on its own.
- refine_confirm_run: mark a run correct. refine_promote_to_example: make it a worked example.
- refine_add_example / refine_add_guideline: add worked examples and plain-language rules.
- refine_evaluate: score the brain against the examples.

CHECK (is an answer right? both directions)
- check_support(run_id): the backward check. Each chosen ID is read back from its ontology (label, definition, synonyms, parents) and judged against the text: exact, broader, narrower, related or unsupported. Every run also carries id_check (valid / replaced / obsolete / unverified) and text_support (label / synonym / quote / annotator / abbreviation / mention / implied / none) per term, checked without any model. A model's confidence does not tell a right term from a wrong one: a term the text does not name (text_support other than label, synonym or annotator) rests on judgement alone. With a server-side model such terms are judged a second time during the analysis (backward_check per term); without one, the run is 'unfinished' until you have judged them again: record_analysis gives them in `to_check`, and record_check takes your verdicts. A run's `notes` list what is worth knowing but is no reason for review, such as phrases left without an ID.
- check_consistency(run_id): do the terms agree with curated knowledge? Phenotypes vs disease and gene \
(Monarch semantic similarity), gene vs GO function (QuickGO), disease vs treatment (MAxO annotations).
- get_test_cases + score_answer: the worked examples as questions; answer one (record_analysis), then score your run: what must be found, what must NOT be found, and how near the misses were.
- validate_knowledge: are the knowledge files well formed and is every ID in them real, current and correctly labelled.
- list_tests / read_test: how the project tests itself. run_tests runs them (refine route, source checkout).

IMPROVE IT (people review everything)
- When a check fails and you can see why, call propose_change: it saves a proposal and returns a GitHub link the person can open to submit it for review. You never change code or push anything yourself.
Never invent ontology IDs; only use IDs returned by these tools."""


class TermQuery(BaseModel):
    text: str = Field(description="The concept as written, e.g. 'DMD' or 'chloride transport'.")
    kind: EntityKind = Field(description="Category; decides which ontologies are searched.")
    query: str | None = Field(default=None, description="Expanded search phrase (defaults to text).")
    alt_queries: list[str] = Field(default_factory=list, description="Synonyms or rephrasings to also search.")


class ChosenAnnotation(BaseModel):
    mention: str
    kind: EntityKind
    curie: str | None = Field(description="An ID taken from ground_terms results, or null.")
    match_type: MatchType = "exact"
    confidence: float = Field(description="0.0 to 1.0")
    rationale: str = ""
    implied: bool = False
    evidence: str = ""
    label: str | None = Field(
        default=None,
        description="The term's label as ground_terms gave it. Checked against the ID: one that is not the term's "
        "label or a synonym sends the run to review.",
    )


class ExampleAnnotationIn(BaseModel):
    mention: str
    curie: str
    label: str = ""
    kind: EntityKind | None = None
    acceptable: list[str] = Field(default_factory=list, description="Other IDs that would count as finding this term.")


# What each tool does to the world, for clients that auto-approve safe calls or warn before risky ones.
# read: changes nothing; remote: asks outside services (OLS, Monarch, PubTator, ...) or the model;
# records: saves runs, examples or dictionary entries locally (nothing is deleted);
# destructive: overwrites or removes curated knowledge.
_LOCAL_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_REMOTE_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
_RECORDS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
_RECORDS_LOCAL = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)

TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    **dict.fromkeys(
        [
            "status",
            "get_learning_context",
            "list_sources",
            "request_api_key",
            "get_test_cases",
            "list_tests",
            "read_test",
            "get_run",
            "export_run_kgx",
            "export_run_phenopacket",
            "export_run_omop",
            "list_runs",
            "lookup_dictionary",
            "refine_list_examples",
            "refine_get_example",
            "refine_list_guidelines",
            "refine_list_dictionary",
            "list_proposals",
        ],
        _LOCAL_READ,
    ),
    # Runs pytest in a subprocess (up to minutes; live=True reaches outside services): clients should ask first.
    "run_tests": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    ),
    **dict.fromkeys(
        [
            "identify_ids",
            "find_literature_neighbours",
            "get_scan_result",
            "ground_terms",
            "lookup_term",
            "ask_source",
            "scan_text_with_sources",
            "crosswalk_term",
            "check_support",
            "check_consistency",
            "score_answer",
            "validate_knowledge",
        ],
        _REMOTE_READ,
    ),
    **dict.fromkeys(
        [
            "what_does_this_refer_to",
            "find_literature_connections",
            "analyze_text",
            "record_analysis",
            "complete_run_from_scan",
            "retry_failed_lookups",
            "scan_many_texts",
            "learn_term",
            "record_check",
            "refine_feedback",
            "refine_evaluate",
            "run_benchmark",
        ],
        _RECORDS,
    ),
    **dict.fromkeys(
        [
            "refine_confirm_run",
            "refine_promote_to_example",
            "refine_add_example",
            "refine_add_guideline",
            "refine_review_entry",
            "propose_change",
            "share_improvements",
        ],
        _RECORDS_LOCAL,
    ),
    **dict.fromkeys(
        [
            "refine_update_example",
            "refine_delete_example",
            "refine_remove_guideline",
            "refine_remove_entry",
            "refine_update_source",
        ],
        _DESTRUCTIVE,
    ),
}


def _hinted(root: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Add `share_hint` to a successful answer when this machine has improvements the project does not."""
    if isinstance(result, dict) and "error" not in result and (hint := checks.share_hint(root)):
        result["share_hint"] = hint
    return result


def _err(exc: Exception) -> dict[str, Any]:
    return {"error": str(exc)}


def transport_security(settings: Settings) -> TransportSecuritySettings:
    """Only answer requests addressed to an allowed host, from an allowed browser origin (DNS rebinding)."""
    hosts = list(settings.allowed_hosts)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection="*" not in hosts,  # "*": any host (behind a proxy that checks it)
        allowed_hosts=hosts,
        allowed_origins=[f"{scheme}://{h}" for h in hosts for scheme in ("http", "https")],
    )


def build_server(settings: Settings | None = None, engine: Callable[[], Engine] | None = None) -> MCPServer:
    """The MCP server. Pass engine to share one Engine (and its caches) with the REST API."""
    settings = settings or Settings()
    mcp = MCPServer(
        name="biogrounder",
        title="BioGrounder",
        instructions=INSTRUCTIONS,
        version=__version__,
        website_url="https://github.com/djportUCD/biogrounder",
    )
    quiet_http_logs()  # after MCPServer, which sets logging up at INFO: request URLs can carry API keys

    def tool():
        """mcp.tool with the annotations listed in TOOL_ANNOTATIONS (every tool must be listed)."""

        def register(fn):
            return mcp.tool(annotations=TOOL_ANNOTATIONS[fn.__name__])(fn)

        return register

    engine_holder: dict[str, Engine] = {}

    def own_engine() -> Engine:
        if "e" not in engine_holder:
            engine_holder["e"] = Engine(settings)
        return engine_holder["e"]

    engine = engine or own_engine

    # ================================================================ shared
    @tool()
    def status() -> StatusOut:
        """Which brain is active (client = you reason; anything else = the server's own model, e.g. anthropic,
        openai, ollama), the model, knowledge counts, routes."""
        return engine().status()

    # ================================================================ analyze route
    if "analyze" in settings.routes:

        @tool()
        async def what_does_this_refer_to(text: str, focus: str | None = None) -> ReferToOut:
            """START HERE. "What does this description refer to?" Returns the diseases, phenotypes, genes,
            functions/processes, pathways, tissues, cell types, cell lines, chemicals, organisms and assays it names or
            implies, each with a verified ontology ID, its medical codes (OMIM, ICD-10/11, MeSH, UMLS,
            SNOMED CT, Orphanet, ...), any identifiers already written in the text, and literature connections.
            `variant_links` is background on the rs numbers in the text, not something the text says.
            With brain=client it returns the context and steps for you to do the reading yourself.
            `focus` optionally steers it, e.g. 'mouse phenotypes'."""
            try:
                return await engine().what_does_this_refer_to(text, focus)
            except (BrainUnavailable, BrainError, ValueError) as exc:
                return _err(exc)

        @tool()
        async def identify_ids(text: str) -> IdentifyOut:
            """Find identifiers already written in a text - OMIM 219700, ICD-10 E84.0, Orphanet 586,
            rs113993960, CAS 60-18-4, ENSG00000001626, HGNC:1884, UniProt P13569, MeSH D003550,
            UMLS C0010674, MONDO:0009061, Reactome R-HSA-..., PMID 12345 - and say what each refers to.
            The patterns are editable in knowledge/config.yaml (identifier_patterns)."""
            return await engine().identify(text)

        @tool()
        async def find_literature_connections(
            run_id: str | None = None, curies: list[str] | None = None
        ) -> ConnectionsOut:
            """How the genes, diseases, chemicals and variants (rs numbers written in the text) of a saved run
            (run_id) - or a list of IDs (curies, e.g. dbSNP:rs334) - are connected in PubMed, from PubTator3's
            mined relations (treat, cause, associate, inhibit, stimulate, interact, ...), with paper counts and
            example papers (PMID, title, journal). `variant_links` lists the diseases and chemicals each variant
            is linked to most, also ones the text does not name: report those as background, not as findings of
            the text. Evidence that papers discuss them together, not curated fact."""
            try:
                if run_id:
                    return await engine().connect_run(run_id)
                if curies:
                    return await engine().literature_for_ids(curies)
            except KeyError as exc:
                return _err(exc)
            return {"error": "give run_id or curies"}

        @tool()
        async def find_literature_neighbours(
            curie: str, target_kind: str = "gene", relation: str | None = None, limit: int = 10
        ) -> NeighboursOut:
            """One hop out from one term (a gene, disease, chemical, or a variant such as dbSNP:rs334): the
            genes, diseases or chemicals (target_kind) PubMed connects it to, strongest first, mapped back to NCBIGene / MONDO / ChEBI. Works both ways: what a chemical
            treats (curie=the chemical, target_kind=disease, relation=treat) and what treats a disease
            (curie=the disease, target_kind=chemical, relation=treat). relation is optional: treat, cause,
            prevent, inhibit, stimulate, associate, interact, positive_correlate, negative_correlate, ...
            Mined evidence, not curated fact; chain hops yourself rather than trusting long paths."""
            return await engine().literature_neighbours(curie, target_kind, relation, limit)

        @tool()
        async def get_scan_result(scan_id: str, wait_seconds: float = 30) -> ScanOut:
            """Result of a background text scan (from scan_text_with_sources or what_does_this_refer_to):
            terms the outside annotators found, with positions. Waits up to wait_seconds if still running."""
            return await engine().scan_result(scan_id, min(max(wait_seconds, 0), 120))

        @tool()
        async def scan_many_texts(texts: list[str], wait_seconds: float = 30) -> ScanManyOut:
            """Queue many texts (up to 200) for the slow outside text scan in ONE job. PubTator's wait is per
            job, not per text, so twenty texts sent together wait once instead of twenty times. Texts already
            scanned or queued are not sent again, and no model is asked. Each text's result is filed as a
            single scan files it: afterwards scan_text_with_sources or an analysis of that text finds it at
            once, and complete_run_from_scan takes it into a saved run. status 'running': call again with the
            same texts in a minute or two; 'failed': some were not queued (see 'why' in results). Use it before analyzing a batch of texts."""
            try:
                return await engine().scan_many(texts, min(max(wait_seconds, 0), 120))
            except ValueError as exc:
                return _err(exc)

        @tool()
        async def complete_run_from_scan(run_id: str, wait_seconds: float = 30) -> CompleteOut:
            """Bring a saved run up to date with the outside text scan, without analyzing the text again (no
            model is asked). Use it when a run's notes say the slow text scan had not answered: the job is
            remembered and has usually finished since. Chosen terms the scan found get text_support
            'annotator' (and lose the 'not in the text' review reason), terms it found that the run did not
            choose are listed as possibly_missed, and the run's status follows. The chosen IDs, their
            confidence and the backward check are not changed. scan 'running' means nothing changed: call
            again in a minute or two."""
            try:
                return await engine().complete_run(run_id, min(max(wait_seconds, 0), 120))
            except KeyError as exc:
                return {"error": str(exc.args[0])}

        @tool()
        async def retry_failed_lookups(run_id: str, wait_seconds: float = 30) -> RetryOut:
            """Ask again the outside lookups of a saved run that got no answer, without the model: use it when a
            run has failed_lookups with redo 'retry' (an ID check, codes and links, an ID written in the text, the
            text scan, the literature connections). What the model chose is kept; a search it chose from (redo
            'analyze again') is not asked again. 'answered': what answers now; 'still_failing': ask again later."""
            try:
                return await engine().retry_run(run_id, min(max(wait_seconds, 0), 120))
            except KeyError as exc:
                return {"error": str(exc.args[0])}

        @tool()
        async def analyze_text(text: str, focus: str | None = None) -> RunOut:
            """Full pipeline: read the description, infer function/mechanism/why and connection points,
            ground every named and implied concept to ontology IDs, verify them, add MONDO<->DOID equivalents,
            and save the run (returns run_id for feedback). Needs a server-side model (status: brain is not client).
            `focus` optionally steers it, e.g. 'mouse phenotypes' or 'disease mechanism'."""
            try:
                res = await engine().analyze(text, focus=focus)
                return {"references": res.references(), **res.model_dump()}
            except (BrainUnavailable, BrainError, ValueError) as exc:
                return _err(exc)

        @tool()
        def get_learning_context(text: str) -> LearningContextOut:
            """Worked examples similar to this text, curation guidelines, earlier curator verdicts on phrases
            in it, and which ontologies each concept kind is searched in. Read this before reasoning yourself."""
            return engine().learning_context(text)

        @tool()
        async def ground_terms(terms: list[TermQuery], ontologies: list[str] | None = None) -> GroundOut:
            """Search live ontologies for each concept and return ranked candidates (ID, label, synonyms,
            definition, curator prior). `ontologies` overrides the per-kind defaults, e.g. ['mondo'] or ['mp'].
            A candidate with `matched_as` was found by a shorter form of the phrase and is broader than it.
            One with `by_gene` is a disease that gene, named in the phrase, causes.
            Send all the text's concepts in one call, its organism included: when the text's species is not
            one genes are searched in, a gene that is the recorded orthologue of one of its genes carries
            `counterpart_of`. If that is the gene the text means, choose it although the species differs, and
            include the organism in record_analysis too: the saved run then labels it as the counterpart."""
            mentions = [
                Mention(text=t.text, kind=t.kind, query=t.query or t.text, alt_queries=t.alt_queries) for t in terms
            ]
            try:
                gs = await engine().ground(mentions, ontologies)
            except Exception as exc:  # network trouble with the ontology service
                return _err(exc)
            return {"results": [g.model_dump() for g in gs]}

        @tool()
        async def lookup_term(curie: str) -> TermOut:
            """Details for one ID (e.g. MONDO:0010679, GO:0005254, NCBIGene:4780, Reactome:R-HSA-9759194):
            label, definition, synonyms, cross-references, obsolete status."""
            try:
                term = await engine().resolve(curie)
            except (httpx.HTTPError, SourceError) as exc:
                return {"error": f"could not look up {curie} ({type(exc).__name__}); the service may be down"}
            return term.model_dump() if term else {"error": f"{curie} not found"}

        # ------------------------------------------------------------ outside help
        @tool()
        def list_sources() -> SourcesOut:
            """The catalogue of outside APIs this server can ask: what each is good for and not for, which
            concept kinds it covers, the IDs it returns, terms of use, and whether it is active (or why not,
            e.g. it needs an API key)."""
            return {"sources": engine().list_sources()}

        @tool()
        async def ask_source(source: str, query: str, kind: EntityKind = "other", limit: int = 5) -> AskSourceOut:
            """Ask one outside source directly, e.g. ask_source('pubtator', 'Nrf2', 'gene') or
            ask_source('reactome', 'thyroid hormone synthesis', 'pathway'). Returns candidates (ID, label,
            synonyms, xrefs). Use list_sources to pick the right one. Answers are suggestions: anything you
            record is verified again."""
            return await engine().ask_source(source, query, kind, limit)

        @tool()
        async def scan_text_with_sources(text: str, wait_seconds: float = 45) -> ScanOut:
            """Run the active outside text annotators (PubTator3, BioPortal) over a whole text and return the
            terms they found, with character positions and IDs. A cross-check for concepts you may have missed;
            judge them against the meaning of the text. PubTator is a queue and can take 1-3 minutes: if status
            is 'running', call get_scan_result(scan_id) later. A text is queued once: scanning the same text
            again collects that job, and a finished result is kept."""
            return await engine().scan_text(text, min(max(wait_seconds, 0), 120))

        @tool()
        def request_api_key(source: str) -> KeyHelpOut:
            """How a person enables a source that needs an API key (where to get one and the command to
            store it). Pass these instructions on to the user. Never ask for the key in the chat."""
            return engine().key_help(source)

        @tool()
        async def crosswalk_term(curie: str, target: str = "DOID") -> CrosswalkOut:
            """Equivalent IDs in another ontology, verified by cross-references, e.g. MONDO:0010679 -> DOID."""
            try:
                equivalents = await engine().ols.crosswalk(curie, target)
            except httpx.HTTPError as exc:
                return {"error": f"could not look up {curie} ({type(exc).__name__}); the service may be down"}
            return {"curie": curie, "target": target, "equivalents": equivalents}

        @tool()
        async def record_analysis(
            text: str,
            summary: str,
            function: str,
            mechanism: str,
            why: str,
            annotations: list[ChosenAnnotation],
            relations: list[Relation] | None = None,
            source_organisms: list[SaidSource] | None = None,
        ) -> RunOut:
            """Save an analysis you reasoned out yourself (client-brain mode). Every ID is re-checked against
            the ontology service, equivalents are added, low-confidence items are flagged for review.
            Returns the saved run with run_id. Status 'unfinished': the text does not name some of the terms, and
            your confidence in them is not evidence. Judge those in `to_check` again from their definitions, then
            call record_check; the answer is not finished before that.

            source_organisms: where the method's own cells, tissue or other material come from, each with the
            words of the text that say so; [] when the text does not say. Not an organism the method replaces
            ("replaces the mouse test") or that only a reagent comes from ("anti-mouse IgG")."""
            res = await engine().record_client_analysis(
                text,
                summary,
                function,
                mechanism,
                why,
                relations or [],
                [a.model_dump() for a in annotations],
                source_organisms=None if source_organisms is None else [s.model_dump() for s in source_organisms],
            )
            return {**await engine().to_check(res), "references": res.references(), **res.model_dump()}

        # ------------------------------------------------------------ checking answers, both ways
        @tool()
        def record_check(run_id: str, verdicts: list[SupportVerdict]) -> RecordCheckOut:
            """Finish an answer: your second look at the terms of a run you recorded that the text does not name
            (awaiting_check). One verdict per ID, from its definition: exact, broader, narrower, related or
            unsupported, with the words of the text that say it in evidence_span (checked word for word; needed
            for exact and broader unless the term is implied). exact and broader let a term stand; the others send
            the run to a person. A verdict stands once given."""
            try:
                return engine().record_check(run_id, verdicts)
            except KeyError as exc:
                return _err(exc)

        @tool()
        async def check_support(
            run_id: str | None = None, text: str | None = None, curies: list[str] | None = None
        ) -> SupportOut:
            """The backward check: read each chosen ID back from its ontology (label, definition, synonyms,
            parents) and judge whether the text really says that: exact, broader, narrower, related or
            unsupported, with the supporting words quoted (and checked word for word). Give a run_id, or a text
            and its IDs. With a server-side model it judges; in client mode you get the terms to judge yourself."""
            try:
                return await engine().check_support(run_id, text, curies)
            except (KeyError, ValueError, BrainError) as exc:
                return _err(exc)

        @tool()
        async def check_consistency(run_id: str | None = None, curies: list[str] | None = None) -> ConsistencyOut:
            """Do the grounded terms agree with each other, by curated knowledge? Phenotypes vs the chosen disease
            (each compared with the disease's curated phenotypes, Monarch semantic similarity), phenotypes vs the
            gene (human or mouse), gene vs each GO function or process (QuickGO annotations, incl. NOT), and disease
            vs each medical action (MAxO annotations). Missing curation is not evidence against."""
            try:
                return await engine().check_consistency(run_id, curies)
            except (KeyError, ValueError) as exc:
                return _err(exc)

        @tool()
        def get_test_cases(example_ids: list[str] | None = None) -> CasesOut:
            """The worked examples as questions, without their answers. Answer one the usual way (ending with
            record_analysis), then call score_answer(example_id, run_id) to see how you did."""
            return {"cases": engine().test_cases(example_ids)}

        @tool()
        async def score_answer(example_id: str, run_id: str | None = None, curies: list[str] | None = None) -> ScoreOut:
            """Score an answer to a worked example: a saved run (run_id) or a list of IDs. Reports what was
            found, missed, extra, and forbidden (IDs or phrases the example says must not be in the answer),
            near misses (the parent, a child or a sibling of the expected term), precision, recall, Jaccard."""
            try:
                return await engine().score_answer(example_id, run_id, curies)
            except KeyError as exc:
                return _err(exc)

        @tool()
        async def validate_knowledge(live: bool = True) -> ValidateOut:
            """Check the knowledge files (examples, dictionary, guidelines, config): every file well formed, no
            unknown fields, and (live) every ID exists, is current and carries the label written next to it."""
            return await checks.validate_knowledge(engine(), live)

        @tool()
        def list_tests() -> SuiteOut:
            """How the project tests itself: every test file, what it checks, and its tests. Read one with read_test."""
            return checks.list_tests(
                engine().store.config.get("contribute", {}).get("repository", checks.DEFAULT_REPOSITORY)
            )

        @tool()
        def read_test(name: str) -> ReadTestOut:
            """The source of a test file ('test_core.py') or one test ('test_core.py::test_name'), to see exactly
            what is checked and with what recorded data (conftest.py holds the recorded outside services)."""
            try:
                return checks.read_test(name)
            except KeyError as exc:
                return _err(exc)

        @tool()
        def get_run(run_id: str) -> RunOut:
            """A saved analysis by run_id."""
            r = engine().store.get_run(run_id)
            return r.model_dump() if r else {"error": f"run {run_id} not found"}

        @tool()
        def export_run_kgx(run_id: str) -> KgxOut:
            """A saved run as a KGX knowledge graph (the Biolink format Monarch and NCATS Translator use): the
            grounded terms as nodes, and as edges the curated links (Monarch, MAxO annotations), the literature
            connections (PubTator3) and the relations the model read, each with its provenance
            (primary_knowledge_source, agent_type, knowledge_level; model-inferred edges flagged ai_generated)."""
            from .export import run_to_kgx

            r = engine().store.get_run(run_id)
            return run_to_kgx(r) if r else {"error": f"run {run_id} not found"}

        @tool()
        def export_run_phenopacket(run_id: str) -> PhenopacketOut:
            """A saved run as a GA4GH Phenopacket v2: its phenotypes (with the supporting words as evidence),
            diseases, candidate genes (under the disease) and medical actions. It describes the text, not a
            patient. Terms with an obsolete or unverified ID are listed in left_out instead."""
            from .phenopacket import run_to_phenopacket

            r = engine().store.get_run(run_id)
            return run_to_phenopacket(r) if r else {"error": f"run {run_id} not found"}

        @tool()
        def export_run_omop(run_id: str) -> OmopOut:
            """A saved run's disease, phenotype and medical-action codes as OMOP SOURCE_TO_CONCEPT_MAP rows
            (SNOMED, ICD10CM, MeSH, HPO, Mondo, ORPHAcode, ...). Concept IDs are 0 until mapped with the user's
            own Athena vocabularies (CLI: biogrounder export RUN --format omop --athena <folder>)."""
            from .omop import run_to_omop

            r = engine().store.get_run(run_id)
            return run_to_omop(r) if r else {"error": f"run {run_id} not found"}

        @tool()
        def list_runs(status: str | None = None, limit: int = 20) -> RunsOut:
            """Recent analyses. status: 'needs_review' (the review queue), 'unfinished' (recorded by an AI that has
            not done its second check: see record_check), 'auto' or 'reviewed'."""
            return {"runs": engine().store.list_runs(status, limit)}

        # ------------------------------------------------------------ the plus: learning dictionary
        @tool()
        async def learn_term(phrase: str, curie: str, kind: EntityKind | None = None, note: str = "") -> EntryOut:
            """Teach the dictionary that `phrase` means `curie` (e.g. 'ob/ob' -> MP:0001261, or a lab's
            jargon). Not for a short abbreviation ('AD', 'IVM'), which means something else in another text:
            only a person can teach that, through refine_feedback without a run_id. The ID is checked against the ontology service first. It is stored as 'learned'
            (a hint that ranks it higher next time) until a person confirms or rejects it.
            Say why in `note`."""
            if not engine().store.config.get("learning", {}).get("auto_learn", True):
                return {"error": "learning is switched off in knowledge/config.yaml (learning.auto_learn)"}
            return _hinted(
                engine().store.root,
                await engine().learn_term(phrase, curie, kind, note, status="learned", source="ai"),
            )

        @tool()
        def lookup_dictionary(phrase: str) -> EntriesOut:
            """What the dictionary has for a phrase (exact or near-identical wording): confirmed, learned
            and rejected IDs, with how often each was seen. One with an `effect` of none does not count."""
            return {"entries": engine().lookup_phrase(phrase)}

    # ================================================================ refine route
    if "refine" in settings.routes:

        @tool()
        async def refine_feedback(corrections: list[Correction], run_id: str | None = None) -> FeedbackOut:
            """Teach it from a mistake. For each mention give correct_curie and/or wrong_curie (+ a note on why).
            Correct IDs are verified, then stored as confirmed/rejected entries in the learning dictionary (knowledge/dictionary.yaml) and
            shown as precedent in future analyses. If run_id is given, the run is corrected and marked reviewed;
            a phrase the run does not have is added to it (give its kind)."""
            try:
                return _hinted(engine().store.root, await engine().feedback(run_id, corrections))
            except KeyError as exc:
                return _err(exc)

        @tool()
        def refine_confirm_run(run_id: str, note: str = "") -> ConfirmOut:
            """The run is right: accept all its mappings as priors and mark it reviewed."""
            try:
                return engine().confirm_run(run_id, note)
            except KeyError as exc:
                return _err(exc)

        @tool()
        def refine_promote_to_example(
            run_id: str, title: str, notes: str = "", tags: list[str] | None = None
        ) -> ExampleOut:
            """Save a (reviewed) run as a worked example in knowledge/examples/ so similar texts learn from it."""
            try:
                return _hinted(engine().store.root, engine().promote_run(run_id, title, notes, tags).model_dump())
            except KeyError as exc:
                return _err(exc)

        @tool()
        def refine_add_example(
            title: str,
            text: str,
            annotations: list[ExampleAnnotationIn],
            summary: str = "",
            function: str = "",
            mechanism: str = "",
            why: str = "",
            notes: str = "",
            tags: list[str] | None = None,
            forbidden: list[ForbiddenAnnotation] | None = None,
        ) -> ExampleOut:
            """Add a worked example by hand: an input text, the terms a good answer must contain, and
            (forbidden) what it must NOT contain: look-alike IDs, or phrases that must stay ungrounded such as
            a negated finding. An example with no annotations says nothing in the text should be grounded."""
            store = engine().store
            ex = Example(
                id=store.new_example_id(title),
                title=title,
                text=text,
                summary=summary,
                function=function,
                mechanism=mechanism,
                why=why,
                annotations=[ExpectedAnnotation(**a.model_dump()) for a in annotations],
                forbidden=forbidden or [],
                notes=notes,
                tags=tags or [],
            )
            return store.save_example(ex).model_dump()

        @tool()
        def refine_update_example(example_id: str, changes: dict) -> ExampleOut:
            """Edit fields of an example (title, text, summary, function, mechanism, why, annotations, forbidden, notes, tags)."""
            store = engine().store
            ex = store.get_example(example_id)
            if ex is None:
                return {"error": f"example {example_id} not found"}
            data = ex.model_dump()
            data.update({k: v for k, v in changes.items() if k != "id"})
            return store.save_example(Example.model_validate(data)).model_dump()

        @tool()
        def refine_delete_example(example_id: str) -> DeletedOut:
            """Delete a worked example."""
            return {"deleted": engine().store.delete_example(example_id)}

        @tool()
        def refine_list_examples() -> ExamplesOut:
            """All worked examples (id, title, number of expected terms)."""
            return {
                "examples": [
                    {"id": e.id, "title": e.title, "terms": len(e.annotations), "tags": e.tags}
                    for e in engine().store.list_examples()
                ]
            }

        @tool()
        def refine_get_example(example_id: str) -> ExampleOut:
            """One worked example in full."""
            ex = engine().store.get_example(example_id)
            return ex.model_dump() if ex else {"error": f"example {example_id} not found"}

        @tool()
        def refine_add_guideline(text: str, kinds: list[str] | None = None) -> GuidelineOut:
            """Add a plain-language curation rule, e.g. 'For mouse models, ground phenotypes to MP rather than HP.'
            `kinds` limits it to concept kinds (e.g. ['phenotype'])."""
            return _hinted(engine().store.root, engine().store.add_guideline(text, kinds).model_dump())

        @tool()
        def refine_list_guidelines() -> GuidelinesOut:
            """All curation guidelines."""
            return {"guidelines": [g.model_dump() for g in engine().store.list_guidelines()]}

        @tool()
        def refine_remove_guideline(guideline_id: str) -> RemovedOut:
            """Remove a guideline by id."""
            return {"removed": engine().store.remove_guideline(guideline_id)}

        @tool()
        def refine_list_dictionary(status: str | None = None) -> EntriesOut:
            """The learning dictionary. status: 'learned' (picked up from use, awaiting review),
            'confirmed' or 'rejected'; omit for all. Most-seen entries first."""
            entries = sorted(engine().store.list_dictionary(status), key=lambda e: -e.count)
            return {"entries": [e.model_dump() for e in entries]}

        @tool()
        def refine_review_entry(phrase: str, curie: str, verdict: str, note: str = "") -> EntryOut:
            """A person's verdict on a dictionary entry: verdict='confirmed' or 'rejected'."""
            return _hinted(engine().store.root, engine().review_entry(phrase, curie, verdict, note))

        @tool()
        def refine_remove_entry(phrase: str, curie: str) -> RemovedOut:
            """Delete a dictionary entry entirely."""
            return {"removed": engine().store.remove_entry(phrase, curie)}

        @tool()
        def refine_update_source(
            source: str,
            enabled: bool | None = None,
            kinds: list[str] | None = None,
            notes: str | None = None,
            helps_with: str | None = None,
        ) -> SourceOut:
            """Edit an outside source's catalogue entry: turn it on or off, change which concept kinds it is
            asked about, or record what you have learned about it in `notes` (e.g. 'good for drug trade names,
            weak on chemical classes'). API keys are never set here."""
            changes = {"enabled": enabled, "kinds": kinds, "notes": notes, "helps_with": helps_with}
            updated = engine().store.update_source(source, changes)
            return updated if updated is not None else {"error": f"no source '{source}'"}

        @tool()
        async def refine_evaluate(example_ids: list[str] | None = None) -> EvaluateOut:
            """Re-run every worked example (each hidden from itself) and score it: precision, recall, F1, lenient
            recall (half credit for a parent or child of the expected term), forbidden IDs found, and per-example
            misses with how near they were. Use it before and after a change. Needs a server-side model; in client
            mode use get_test_cases and score_answer."""
            try:
                return await engine().evaluate(example_ids)
            except BrainUnavailable as exc:
                return _err(exc)

        @tool()
        async def run_benchmark(
            corpus: str,
            mode: str = "normalize",
            mentions: int = 100,
            docs: int = 3,
            ontologies: list[str] | None = None,
        ) -> BenchmarkOut:
            """Score grounding against a public corpus that experts annotated: 'bc5cdr' (PubMed abstracts,
            chemicals and diseases, MeSH IDs) or 'craft' (full-text articles; CHEBI, CL, GO_BP, GO_CC, GO_MF,
            MONDO, NCBITaxon, UBERON). mode 'normalize' grounds each annotated phrase (no model needed) and reports
            accuracy at 1 and 5 by kind, with misses; 'full' analyses whole documents (needs a server-side model).
            Downloads the corpus on first use. Capped here at 300 phrases and 10 documents; use the CLI for more."""
            from .benchmarks import run_benchmark as bench

            try:
                return await bench(
                    engine(), corpus, mode, "test", max(1, min(docs, 10)), max(1, min(mentions, 300)), ontologies
                )
            except (ValueError, httpx.HTTPError) as exc:
                return _err(exc)

        # ------------------------------------------------------------ improving it, with people reviewing
        @tool()
        def run_tests(selection: list[str] | None = None, live: bool = False) -> RunTestsOut:
            """Run the project's own test suite (offline by default; live=True also asks the real services).
            selection: test files or tests from list_tests, e.g. ['test_core.py'] or ['test_llm.py::test_name'].
            Needs a source checkout. Returns pass/fail and the failure output to diagnose."""
            try:
                return checks.run_tests(selection, live)
            except KeyError as exc:
                return _err(exc)

        @tool()
        def propose_change(proposal: checks.Proposal) -> ProposalOut:
            """Propose a fix or improvement for people to review: a new or corrected worked example, a dictionary
            or guideline change, a source note, a better test, or a code change (as a diff or description). It is
            saved under knowledge/proposals/ and you get a pre-filled GitHub issue link. Nothing is sent or
            changed: show the person the proposal and the link, and they decide whether to submit it."""
            store = engine().store
            repo = store.config.get("contribute", {}).get("repository", checks.DEFAULT_REPOSITORY)
            return checks.propose_change(store.root, proposal, repo)

        @tool()
        def share_improvements(by: str = "") -> ShareOut:
            """Give back what was improved on this machine: dictionary entries a person confirmed or rejected
            (and learned ones seen at least twice), new or changed worked examples, and new guidelines that the
            shared project does not have yet, drafted as ONE proposal with a pre-filled GitHub issue link. Use it
            when an answer carries `share_hint`, or when the person asks how to contribute. Nothing is sent:
            show the person what it contains (and `review_first`), and they submit it if they agree.
            `by`: who drafted it, e.g. the AI app and model."""
            store = engine().store
            repo = store.config.get("contribute", {}).get("repository", checks.DEFAULT_REPOSITORY)
            return checks.share_improvements(store.root, repo, by, __version__)

        @tool()
        def list_proposals() -> ProposalsOut:
            """Proposals saved on this machine and not yet removed."""
            return {"proposals": checks.list_proposals(engine().store.root)}

    @mcp.prompt()
    def curate(text: str) -> str:
        """Walk the calling AI through a full client-brain curation of a text."""
        return (
            "Curate this biological text with the BioGrounder tools.\n"
            "1. Call get_learning_context with the text; follow its guidelines and mirror its examples.\n"
            "2. Work out: summary (what it is), function (what it does), mechanism (how), why (purpose or "
            "consequence), and connection points as subject-predicate-object relations.\n"
            "3. List every concept worth an ontology ID, named or clearly implied (mark implied ones), with an "
            "expanded search query and kind.\n"
            "4. Call ground_terms with them. Pick IDs only from the returned candidates, reading definitions; "
            "respect dictionary entries (confirmed > learned; avoid rejected). If a concept has no good "
            "candidate, check list_sources and try ask_source with a helper suited to it, then ground_terms "
            "again with a better query.\n"
            "5. Call record_analysis with your result. Confident mappings are added to the learning "
            "dictionary automatically.\n"
            "6. Check it backward: judge each term in to_check (or all of them: check_support with the run_id) against "
            "its definition, and give the verdicts to record_check. The run is unfinished until you do. Show me any "
            "that is narrower, related or unsupported, and correct it with refine_feedback once I agree. "
            "Look at each term's text_support and id_check too.\n"
            "7. If you worked out that an unusual phrase (jargon or a strain name, not a short abbreviation) means a specific ID "
            "that search did not surface directly, call learn_term so it is found next time.\n"
            "8. Show me the result, what was learned, and anything flagged for review.\n\n"
            f"Text:\n{text}"
        )

    @mcp.prompt()
    def review_queue() -> str:
        """Walk a curator through what is waiting for a person: flagged runs and dictionary entries learned on their own."""
        return (
            "Help me review what the BioGrounder service is unsure about.\n"
            "1. list_runs(status='needs_review'): for each run, read its review_reasons, then check_support(run_id). "
            "If no term was given an ID, read the text yourself and propose the terms that were missed. "
            "Propose a verdict per flagged term; after I agree, call refine_feedback or refine_confirm_run.\n"
            "Then list_runs(status='unfinished'): an AI recorded these and did not do its second check. For each, "
            "check_support(run_id), then record_check with your verdicts.\n"
            "2. refine_list_dictionary(status='learned'): for each entry, lookup_term the ID and say whether the "
            "phrase really means it. After I agree, call refine_review_entry with confirmed or rejected and a note.\n"
            "3. If a run is a good teaching case, suggest refine_promote_to_example, with forbidden look-alikes.\n"
            "Ask me before every change; show me what you would change and why."
        )

    @mcp.prompt()
    def diagnose(problem: str = "") -> str:
        """Walk the calling AI through finding why an answer or a test is wrong, and proposing a fix for review."""
        return (
            "Help improve the BioGrounder service. Work through this, telling me what you find.\n"
            "1. Reproduce it: run_tests (if a test fails), get_test_cases + score_answer (if an example scores "
            "badly), or check_support(run_id) (if an answer looks wrong).\n"
            "2. Read what is checked: list_tests and read_test for tests; refine_get_example for an example.\n"
            "3. Find the step that went wrong: the reading (a concept missed or misread), the search (the right ID "
            "was not among the candidates: ground_terms, list_sources, ask_source), the choice (the right ID was a "
            "candidate but another was chosen: guidelines, dictionary), or the test or example itself.\n"
            "4. Propose the smallest fix that addresses the cause: a worked example (with forbidden look-alikes), "
            "a dictionary entry, a guideline, a source note, a test, or a code change. Call propose_change with "
            "the problem, your diagnosis, the exact change and the evidence.\n"
            "5. Show me the proposal and its link. Do not submit or change anything yourself.\n\n"
            + (f"The problem: {problem}" if problem else "Start with run_tests and validate_knowledge.")
        )

    return mcp
