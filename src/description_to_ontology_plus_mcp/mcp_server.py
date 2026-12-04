"""MCP server. Two routes:

  analyze  - read a description, ground it, look terms up (read-only except for saving runs)
  refine   - teach the service: feedback, examples, guidelines, evaluation (writes knowledge/)

Set DESCRIPTION_TO_ONTOLOGY_ROUTES=analyze to expose only the first route (e.g. on a shared public server).
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from .brain import BrainError
from .config import Settings
from .models import Correction, EntityKind, Example, ExpectedAnnotation, MatchType, Mention, Relation
from .pipeline import BrainUnavailable, Engine

INSTRUCTIONS = """THE QUESTION THIS SERVER ANSWERS: "What disease, function, gene, tissue, cell type, chemical, \
pathway, organism, assay, ontology term, medical code or ID does this description refer to?"
Start with what_does_this_refer_to(text). It returns the answer grouped by category, with verified IDs, \
medical codes (OMIM, ICD-10/11, MeSH, UMLS, SNOMED CT, Orphanet, ...), identifiers already written in the text, \
and how the findings connect in the literature (PubTator3). Without a server-side brain it hands you the \
context and the steps, and you do the reading.

Description to Ontology reads a biological description (gene, protein, variant, mouse model, \
pathway, abstract) and returns what it is, what it does, how and why, plus the concepts grounded \
to live ontology IDs (MONDO, Disease Ontology, GO, HPO, MP, UBERON, CL, ChEBI, BAO/OBI assays, NCBI Gene, NCBI Taxonomy, Reactome).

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
PubTator can take 1-2 minutes: if the answer says status=running, call get_scan_result(scan_id) later.
- identify_ids: identifiers already written in a text (OMIM 219700, ICD-10 E84.0, rs113993960, CAS 60-18-4, \
ENSG..., HGNC:..., UniProt, MeSH, UMLS CUI, PMID) and what each refers to.
- find_literature_neighbours(curie, target_kind, relation): one hop out from one term, both ways (what treats \
this disease? which genes does this chemical affect?).
- find_literature_connections: how a run's genes, diseases and chemicals are connected in PubMed (treat, cause, \
associate, inhibit, ...), with paper counts and example papers. Mined text, not curated fact.
- Some helpers need an API key. NEVER ask the user to paste a key into the chat and never accept one: call request_api_key and pass on its instructions (the person runs a command in their own terminal).

PLUS: the learning dictionary (it learns while you use it)
- Every saved analysis adds its confident, exact, verified mappings of new phrasings to the \
dictionary as 'learned' entries; they rank higher next time and grow stronger each time they recur.
- learn_term: when you work out that a phrase means a specific ID (for example a lab's jargon or \
an abbreviation), add it yourself. lookup_dictionary: see what it has learned for a phrase.
- Learned entries are hints until a person confirms or rejects them (refine route).

REFINE route (a person teaches it; nothing is hard-coded, everything is an editable file)
- refine_feedback: correct a run (right ID, wrong ID) -> confirmed / rejected dictionary entries.
- refine_list_dictionary(status='learned') + refine_review_entry: review what it learned on its own.
- refine_confirm_run: mark a run correct. refine_promote_to_example: make it a worked example.
- refine_add_example / refine_add_guideline: add worked examples and plain-language rules.
- refine_evaluate: score the brain against the examples.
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
    label: str | None = None


class ExampleAnnotationIn(BaseModel):
    mention: str
    curie: str
    label: str = ""
    kind: EntityKind | None = None


def _err(exc: Exception) -> dict[str, Any]:
    return {"error": str(exc)}


def build_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings()
    mcp = MCPServer(name="description-to-ontology-plus-mcp", instructions=INSTRUCTIONS, version="0.1.0")
    engine_holder: dict[str, Engine] = {}

    def engine() -> Engine:
        if "e" not in engine_holder:
            engine_holder["e"] = Engine(settings)
        return engine_holder["e"]

    # ================================================================ shared
    @mcp.tool()
    def status() -> dict:
        """Which brain is active (client = you reason; anything else = the server's own model, e.g. anthropic,
        openai, ollama), the model, knowledge counts, routes."""
        return engine().status()

    # ================================================================ analyze route
    if "analyze" in settings.routes:

        @mcp.tool()
        async def what_does_this_refer_to(text: str, focus: str | None = None) -> dict:
            """START HERE. "What does this description refer to?" Returns the diseases, phenotypes, genes,
            functions/processes, pathways, tissues, cell types, chemicals, organisms and assays it names or
            implies, each with a verified ontology ID, its medical codes (OMIM, ICD-10/11, MeSH, UMLS,
            SNOMED CT, Orphanet, ...), any identifiers already written in the text, and literature connections.
            With brain=client it returns the context and steps for you to do the reading yourself.
            `focus` optionally steers it, e.g. 'mouse phenotypes'."""
            try:
                return await engine().what_does_this_refer_to(text, focus)
            except (BrainUnavailable, BrainError, ValueError) as exc:
                return _err(exc)

        @mcp.tool()
        async def identify_ids(text: str) -> dict:
            """Find identifiers already written in a text - OMIM 219700, ICD-10 E84.0, Orphanet 586,
            rs113993960, CAS 60-18-4, ENSG00000001626, HGNC:1884, UniProt P13569, MeSH D003550,
            UMLS C0010674, MONDO:0009061, Reactome R-HSA-..., PMID 12345 - and say what each refers to.
            The patterns are editable in knowledge/config.yaml (identifier_patterns)."""
            return await engine().identify(text)

        @mcp.tool()
        async def find_literature_connections(run_id: str | None = None, curies: list[str] | None = None) -> dict:
            """How the genes, diseases and chemicals of a saved run (run_id) - or a list of IDs (curies) -
            are connected in PubMed, from PubTator3's mined relations (treat, cause, associate, inhibit,
            stimulate, interact, ...), with paper counts and example papers (PMID, title, journal).
            Evidence that papers discuss them together, not curated fact."""
            try:
                if run_id:
                    return await engine().connect_run(run_id)
                if curies:
                    return await engine().literature_for_ids(curies)
            except KeyError as exc:
                return _err(exc)
            return {"error": "give run_id or curies"}

        @mcp.tool()
        async def find_literature_neighbours(curie: str, target_kind: str = "gene", relation: str | None = None,
                                             limit: int = 10) -> dict:
            """One hop out from one term: the genes, diseases or chemicals (target_kind) PubMed connects it
            to, strongest first, mapped back to NCBIGene / MONDO / ChEBI. Works both ways: what a chemical
            treats (curie=the chemical, target_kind=disease, relation=treat) and what treats a disease
            (curie=the disease, target_kind=chemical, relation=treat). relation is optional: treat, cause,
            prevent, inhibit, stimulate, associate, interact, positive_correlate, negative_correlate, ...
            Mined evidence, not curated fact; chain hops yourself rather than trusting long paths."""
            return await engine().literature_neighbours(curie, target_kind, relation, limit)

        @mcp.tool()
        async def get_scan_result(scan_id: str, wait_seconds: float = 30) -> dict:
            """Result of a background text scan (from scan_text_with_sources or what_does_this_refer_to):
            terms the outside annotators found, with positions. Waits up to wait_seconds if still running."""
            return await engine().scan_result(scan_id, min(max(wait_seconds, 0), 120))

        @mcp.tool()
        async def analyze_text(text: str, focus: str | None = None) -> dict:
            """Full pipeline: read the description, infer function/mechanism/why and connection points,
            ground every named and implied concept to ontology IDs, verify them, add MONDO<->DOID equivalents,
            and save the run (returns run_id for feedback). Needs a server-side model (status: brain is not client).
            `focus` optionally steers it, e.g. 'mouse phenotypes' or 'disease mechanism'."""
            try:
                res = await engine().analyze(text, focus=focus)
                return {"references": res.references(), **res.model_dump()}
            except (BrainUnavailable, BrainError, ValueError) as exc:
                return _err(exc)

        @mcp.tool()
        def get_learning_context(text: str) -> dict:
            """Worked examples similar to this text, curation guidelines, earlier curator verdicts on phrases
            in it, and which ontologies each concept kind is searched in. Read this before reasoning yourself."""
            return engine().learning_context(text)

        @mcp.tool()
        async def ground_terms(terms: list[TermQuery], ontologies: list[str] | None = None) -> dict:
            """Search live ontologies for each concept and return ranked candidates (ID, label, synonyms,
            definition, curator prior). `ontologies` overrides the per-kind defaults, e.g. ['mondo'] or ['mp']."""
            mentions = [
                Mention(text=t.text, kind=t.kind, query=t.query or t.text, alt_queries=t.alt_queries) for t in terms
            ]
            try:
                gs = await engine().ground(mentions, ontologies)
            except Exception as exc:  # network trouble with the ontology service
                return _err(exc)
            return {"results": [g.model_dump() for g in gs]}

        @mcp.tool()
        async def lookup_term(curie: str) -> dict:
            """Details for one ID (e.g. MONDO:0010679, GO:0005254, NCBIGene:4780, Reactome:R-HSA-9759194):
            label, definition, synonyms, cross-references, obsolete status."""
            term = await engine().resolve(curie)
            return term.model_dump() if term else {"error": f"{curie} not found"}

        # ------------------------------------------------------------ outside help
        @mcp.tool()
        def list_sources() -> dict:
            """The catalogue of outside APIs this server can ask: what each is good for and not for, which
            concept kinds it covers, the IDs it returns, terms of use, and whether it is active (or why not,
            e.g. it needs an API key)."""
            return {"sources": engine().list_sources()}

        @mcp.tool()
        async def ask_source(source: str, query: str, kind: EntityKind = "other", limit: int = 5) -> dict:
            """Ask one outside source directly, e.g. ask_source('pubtator', 'Nrf2', 'gene') or
            ask_source('reactome', 'thyroid hormone synthesis', 'pathway'). Returns candidates (ID, label,
            synonyms, xrefs). Use list_sources to pick the right one. Answers are suggestions: anything you
            record is verified again."""
            return await engine().ask_source(source, query, kind, limit)

        @mcp.tool()
        async def scan_text_with_sources(text: str, wait_seconds: float = 45) -> dict:
            """Run the active outside text annotators (PubTator3, BioPortal) over a whole text and return the
            terms they found, with character positions and IDs. A cross-check for concepts you may have missed;
            judge them against the meaning of the text. PubTator can take 1-2 minutes: if status is 'running',
            call get_scan_result(scan_id) later."""
            return await engine().scan_text(text, min(max(wait_seconds, 0), 120))

        @mcp.tool()
        def request_api_key(source: str) -> dict:
            """How a person enables a source that needs an API key (where to get one and the command to
            store it). Pass these instructions on to the user. Never ask for the key in the chat."""
            return engine().key_help(source)

        @mcp.tool()
        async def crosswalk_term(curie: str, target: str = "DOID") -> dict:
            """Equivalent IDs in another ontology, verified by cross-references, e.g. MONDO:0010679 -> DOID."""
            return {"curie": curie, "target": target, "equivalents": await engine().ols.crosswalk(curie, target)}

        @mcp.tool()
        async def record_analysis(
            text: str,
            summary: str,
            function: str,
            mechanism: str,
            why: str,
            annotations: list[ChosenAnnotation],
            relations: list[Relation] | None = None,
        ) -> dict:
            """Save an analysis you reasoned out yourself (client-brain mode). Every ID is re-checked against
            the ontology service, equivalents are added, low-confidence items are flagged for review.
            Returns the saved run with run_id."""
            res = await engine().record_client_analysis(
                text,
                summary,
                function,
                mechanism,
                why,
                relations or [],
                [a.model_dump() for a in annotations],
            )
            return {"references": res.references(), **res.model_dump()}

        @mcp.tool()
        def get_run(run_id: str) -> dict:
            """A saved analysis by run_id."""
            r = engine().store.get_run(run_id)
            return r.model_dump() if r else {"error": f"run {run_id} not found"}

        @mcp.tool()
        def list_runs(status: str | None = None, limit: int = 20) -> dict:
            """Recent analyses. status: 'needs_review' (the review queue), 'auto' or 'reviewed'."""
            return {"runs": engine().store.list_runs(status, limit)}

        # ------------------------------------------------------------ the plus: learning dictionary
        @mcp.tool()
        async def learn_term(phrase: str, curie: str, kind: EntityKind | None = None, note: str = "") -> dict:
            """Teach the dictionary that `phrase` means `curie` (e.g. 'ob/ob' -> MP:0001261, or a lab's
            shorthand). The ID is checked against the ontology service first. It is stored as 'learned'
            (a hint that ranks it higher next time) until a person confirms or rejects it.
            Say why in `note`."""
            if not engine().store.config.get("learning", {}).get("auto_learn", True):
                return {"error": "learning is switched off in knowledge/config.yaml (learning.auto_learn)"}
            return await engine().learn_term(phrase, curie, kind, note, status="learned", source="ai")

        @mcp.tool()
        def lookup_dictionary(phrase: str) -> dict:
            """What the dictionary has for a phrase (exact or near-identical wording): confirmed, learned
            and rejected IDs, with how often each was seen."""
            return {"entries": [e.model_dump() for e in engine().store.entries_for_phrase(phrase)]}

    # ================================================================ refine route
    if "refine" in settings.routes:

        @mcp.tool()
        async def refine_feedback(corrections: list[Correction], run_id: str | None = None) -> dict:
            """Teach it from a mistake. For each mention give correct_curie and/or wrong_curie (+ a note on why).
            Correct IDs are verified, then stored as confirmed/rejected entries in the learning dictionary (knowledge/dictionary.yaml) and
            shown as precedent in future analyses. If run_id is given, the run is corrected and marked reviewed."""
            try:
                return await engine().feedback(run_id, corrections)
            except KeyError as exc:
                return _err(exc)

        @mcp.tool()
        def refine_confirm_run(run_id: str, note: str = "") -> dict:
            """The run is right: accept all its mappings as priors and mark it reviewed."""
            try:
                return engine().confirm_run(run_id, note)
            except KeyError as exc:
                return _err(exc)

        @mcp.tool()
        def refine_promote_to_example(run_id: str, title: str, notes: str = "", tags: list[str] | None = None) -> dict:
            """Save a (reviewed) run as a worked example in knowledge/examples/ so similar texts learn from it."""
            try:
                return engine().promote_run(run_id, title, notes, tags).model_dump()
            except KeyError as exc:
                return _err(exc)

        @mcp.tool()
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
        ) -> dict:
            """Add a worked example by hand: an input text and the terms a good answer should contain."""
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
                notes=notes,
                tags=tags or [],
            )
            return store.save_example(ex).model_dump()

        @mcp.tool()
        def refine_update_example(example_id: str, changes: dict) -> dict:
            """Edit fields of an example (title, text, summary, function, mechanism, why, annotations, notes, tags)."""
            store = engine().store
            ex = store.get_example(example_id)
            if ex is None:
                return {"error": f"example {example_id} not found"}
            data = ex.model_dump()
            data.update({k: v for k, v in changes.items() if k != "id"})
            return store.save_example(Example.model_validate(data)).model_dump()

        @mcp.tool()
        def refine_delete_example(example_id: str) -> dict:
            """Delete a worked example."""
            return {"deleted": engine().store.delete_example(example_id)}

        @mcp.tool()
        def refine_list_examples() -> dict:
            """All worked examples (id, title, number of expected terms)."""
            return {
                "examples": [
                    {"id": e.id, "title": e.title, "terms": len(e.annotations), "tags": e.tags}
                    for e in engine().store.list_examples()
                ]
            }

        @mcp.tool()
        def refine_get_example(example_id: str) -> dict:
            """One worked example in full."""
            ex = engine().store.get_example(example_id)
            return ex.model_dump() if ex else {"error": f"example {example_id} not found"}

        @mcp.tool()
        def refine_add_guideline(text: str, kinds: list[str] | None = None) -> dict:
            """Add a plain-language curation rule, e.g. 'For mouse models, ground phenotypes to MP rather than HP.'
            `kinds` limits it to concept kinds (e.g. ['phenotype'])."""
            return engine().store.add_guideline(text, kinds).model_dump()

        @mcp.tool()
        def refine_list_guidelines() -> dict:
            """All curation guidelines."""
            return {"guidelines": [g.model_dump() for g in engine().store.list_guidelines()]}

        @mcp.tool()
        def refine_remove_guideline(guideline_id: str) -> dict:
            """Remove a guideline by id."""
            return {"removed": engine().store.remove_guideline(guideline_id)}

        @mcp.tool()
        def refine_list_dictionary(status: str | None = None) -> dict:
            """The learning dictionary. status: 'learned' (picked up from use, awaiting review),
            'confirmed' or 'rejected'; omit for all. Most-seen entries first."""
            entries = sorted(engine().store.list_dictionary(status), key=lambda e: -e.count)
            return {"entries": [e.model_dump() for e in entries]}

        @mcp.tool()
        def refine_review_entry(phrase: str, curie: str, verdict: str, note: str = "") -> dict:
            """A person's verdict on a dictionary entry: verdict='confirmed' or 'rejected'."""
            return engine().review_entry(phrase, curie, verdict, note)

        @mcp.tool()
        def refine_remove_entry(phrase: str, curie: str) -> dict:
            """Delete a dictionary entry entirely."""
            return {"removed": engine().store.remove_entry(phrase, curie)}

        @mcp.tool()
        def refine_update_source(
            source: str,
            enabled: bool | None = None,
            kinds: list[str] | None = None,
            notes: str | None = None,
            helps_with: str | None = None,
        ) -> dict:
            """Edit an outside source's catalogue entry: turn it on or off, change which concept kinds it is
            asked about, or record what you have learned about it in `notes` (e.g. 'good for drug trade names,
            weak on chemical classes'). API keys are never set here."""
            changes = {"enabled": enabled, "kinds": kinds, "notes": notes, "helps_with": helps_with}
            updated = engine().store.update_source(source, changes)
            return updated if updated is not None else {"error": f"no source '{source}'"}

        @mcp.tool()
        async def refine_evaluate(example_ids: list[str] | None = None) -> dict:
            """Re-run every worked example (each hidden from itself) and report precision/recall of the IDs.
            Use it after changing guidelines or examples to see whether the change helped. Needs a server-side model."""
            try:
                return await engine().evaluate(example_ids)
            except BrainUnavailable as exc:
                return _err(exc)

    @mcp.prompt()
    def curate(text: str) -> str:
        """Walk the calling AI through a full client-brain curation of a text."""
        return (
            "Curate this biological text with the Description to Ontology tools.\n"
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
            "6. If you worked out that an unusual phrase (jargon, abbreviation, strain name) means a specific ID "
            "that search did not surface directly, call learn_term so it is found next time.\n"
            "7. Show me the result, what was learned, and anything flagged for review.\n\n"
            f"Text:\n{text}"
        )

    return mcp
