"""What each MCP tool returns, as JSON Schema (the tool's outputSchema) for clients and AIs to rely on.

Every output is an open TypedDict: every key is optional (a tool that cannot answer returns just `error`), and
keys not listed here still come through. So the schemas say what to expect without ever rejecting or trimming an
answer. tests/test_outputs.py calls every tool and checks that its output passes through its schema unchanged.
"""

from __future__ import annotations

from typing import Any, TypedDict

from pydantic import BaseModel, ConfigDict, with_config

from .models import AnalysisResult, DictionaryEntry, Example, Grounding, Guideline, Relation
from .ols import TermDetail

_open = with_config(ConfigDict(extra="allow"))


def _from_model(model: type[BaseModel], name: str, doc: str, **more: Any) -> type:
    """An open TypedDict with the model's fields (all optional), plus `error` and any extra fields given."""
    fields = {n: f.annotation for n, f in model.model_fields.items()}
    td = TypedDict(name, {**fields, **more, "error": str}, total=False)  # type: ignore[misc]
    td.__doc__ = doc
    td.__module__ = __name__
    return _open(td)


@_open
class Out(TypedDict, total=False):
    error: str
    """Set instead of the usual keys when the tool could not answer, saying why."""


# ------------------------------------------------------------------ shared pieces
@_open
class IdentifierFound(TypedDict, total=False):
    """An identifier written in the text (OMIM 219700, rs113993960, ...) and what it refers to."""

    found: str
    system: str
    id: str | None
    start: int
    end: int
    refers_to: dict[str, Any] | None


@_open
class LiteratureEntity(TypedDict, total=False):
    pubtator_id: str
    name: str
    matched_by: str
    kind: str
    curies: list[str]
    labels: list[str]


@_open
class Connection(TypedDict, total=False):
    """Two terms PubMed connects (PubTator3 mined relations): evidence they are discussed together, not curated fact."""

    subject: str
    subject_id: str
    relation: str
    directed: bool
    object: str
    object_id: str
    publications: int
    example_papers: list[dict[str, Any]]


@_open
class VariantLinks(TypedDict, total=False):
    """The diseases and chemicals PubMed links a variant to most (PubTator3). Background the text need not name.
    `note` says why there are none, or which could not be asked for."""

    id: str
    label: str
    about: str
    links: list[dict[str, Any]]
    note: str


@_open
class ScanHint(TypedDict, total=False):
    """A term an outside text annotator found, with its character span in the text."""

    text: str
    curie: str
    label: str
    source: str
    start: int | None
    end: int | None


@_open
class PhenotypeFit(TypedDict, total=False):
    """How a disease's or gene's curated phenotypes fit the phenotypes in the answer."""

    term: str
    label: str | None
    via: str | None
    curated_phenotypes: int
    phenotypes_matched: str
    verdict: str
    matches: list[dict[str, Any]]


@_open
class RunSummary(TypedDict, total=False):
    run_id: str
    created: str | None
    status: str | None
    summary: str | None
    text_preview: str | None
    review_reasons: list[str]
    awaiting_check: list[str]


@_open
class QuestionCase(TypedDict, total=False):
    example_id: str
    title: str
    text: str


@_open
class ExampleSummary(TypedDict, total=False):
    id: str
    title: str
    terms: int
    tags: list[str]


# ------------------------------------------------------------------ model-shaped outputs
TermOut = _from_model(
    TermDetail, "TermOut", "One ID looked up at its source: label, definition, synonyms, xrefs, obsolete status."
)
RunOut = _from_model(
    AnalysisResult,
    "RunOut",
    "A saved analysis: the reading, every grounded term with its checks (id_check, text_support), and why it "
    "needs review, if it does (`notes` are worth knowing but no reason for review). `references` groups the terms by category.",
    references=dict[str, list[dict[str, Any]]],
    next=str,
    to_check=list[dict[str, Any]],
    source_organism=str,
    failed_sources=list[str],
)
ExampleOut = _from_model(
    Example, "ExampleOut", "A worked example: the text, what must be found and what must not.", share_hint=str
)
GuidelineOut = _from_model(Guideline, "GuidelineOut", "A plain-language curation rule.", share_hint=str)


# ------------------------------------------------------------------ one per tool (or family of tools)
@_open
class StatusOut(Out, total=False):
    brain: str
    model: str | None
    knowledge_dir: str
    examples: int
    guidelines: int
    dictionary: dict[str, int]
    auto_learn: bool
    routes: list[str]
    ontology_service: str
    sources: dict[str, str]


@_open
class ReferToOut(Out, total=False):
    """With a server-side model: the answer by category (`answer`) and the saved run_id. In client mode: `mode`,
    the learning `context`, the identifiers already in the text and the `steps` for the calling AI to follow."""

    answer: dict[str, list[dict[str, Any]]]
    summary: str
    function: str
    mechanism: str
    why: str
    connections: list[Relation]
    literature_connections: list[Connection]
    variant_links: list[VariantLinks]
    run_id: str
    status: str
    review_reasons: list[str]
    notes: list[str]
    mode: str
    identifiers_in_text: list[IdentifierFound]
    context: dict[str, Any]
    outside_scan: dict[str, Any] | str | None  # a string says why there was no scan
    steps: list[str]


@_open
class IdentifyOut(Out, total=False):
    identifiers: list[IdentifierFound]


@_open
class ConnectionsOut(Out, total=False):
    run_id: str | None
    entities: list[LiteratureEntity]
    connections: list[Connection]
    variant_links: list[VariantLinks]
    not_mapped: list[str]
    skipped_over_limit: list[Any]
    not_covered: list[Any]
    below_min_publications: int
    note: str


@_open
class NeighboursOut(Out, total=False):
    curie: str
    label: str | None
    pubtator_id: str | None
    target_kind: str
    relation: str | None
    neighbours: list[dict[str, Any]]
    note: str


@_open
class ScanOut(Out, total=False):
    """status 'running': call get_scan_result(scan_id) later. status 'done': the hints."""

    scan_id: str
    status: str
    elapsed_seconds: float
    next: str
    annotators: list[str]
    hints: list[ScanHint]
    warnings: list[str]


@_open
class ScanManyOut(Out, total=False):
    """status 'done': every text's result is filed. 'running': ask again with the same texts. 'failed':
    some texts were not queued, or their job was refused or lost (see 'why' in results)."""

    status: str
    annotator: str
    texts: int
    different_texts: int
    kept_already: int
    queued_already: int
    sent: int
    jobs: int
    done: int
    waiting: int
    failed: int
    results: list[dict[str, Any]]
    next: str
    note: str


@_open
class RetryOut(Out, total=False):
    """What a retry asked again: 'answered' now, 'still_failing' (ask again later), and 'needs_new_analysis'
    (a search the model chose from). status and incomplete are the run's after it."""

    run_id: str
    status_was: str
    status: str
    incomplete: bool
    retried: int
    answered: list[dict[str, Any]]
    still_failing: list[dict[str, Any]]
    needs_new_analysis: list[dict[str, Any]]
    failed_sources: list[str]
    scan: str
    note: str


@_open
class CompleteOut(Out, total=False):
    """scan 'complete': the run now holds what the annotators found. 'running': unchanged, ask again later.
    'incomplete': an annotator failed (see warnings); what the others found was taken in."""

    run_id: str
    scan: str
    annotators: list[str]
    hints_added: int
    newly_supported: list[dict[str, Any]]
    possibly_missed: list[ScanHint]
    status_was: str
    status: str
    review_reasons: list[str]
    warnings: list[str]
    next: str
    note: str


@_open
class LearningContextOut(Out, total=False):
    examples: list[Example]
    guidelines: list[Guideline]
    dictionary: list[DictionaryEntry]
    kind_ontologies: dict[str, list[str]]
    outside_sources: list[dict[str, Any]]


@_open
class GroundOut(Out, total=False):
    results: list[Grounding]


@_open
class SourcesOut(Out, total=False):
    sources: list[dict[str, Any]]


@_open
class AskSourceOut(Out, total=False):
    source: str
    query: str
    kind: str
    candidates: list[TermOut]  # type: ignore[valid-type]
    note: str


@_open
class KeyHelpOut(Out, total=False):
    source: str
    how_to_get_a_key: str
    store_it: str
    or_set_env: str | None
    important: str
    status: dict[str, Any]


@_open
class CrosswalkOut(Out, total=False):
    curie: str
    target: str
    equivalents: list[str]


@_open
class SupportOut(Out, total=False):
    """With a server-side model, `verdicts` per term; in client mode the `terms` to judge and `instructions`."""

    text: str
    terms: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]
    checked_by: str | None
    awaiting_check: list[str]
    instructions: str


@_open
class RecordCheckOut(Out, total=False):
    """What was taken of the verdicts, what was not and why, and whether the run is finished."""

    run_id: str
    status: str
    taken: list[str]
    not_taken: list[dict[str, str]]
    awaiting_check: list[str]
    review_reasons: list[str]


@_open
class ConsistencyOut(Out, total=False):
    phenotypes_vs_disease: list[PhenotypeFit]
    phenotypes_vs_gene: list[PhenotypeFit]
    best_fitting_diseases: list[dict[str, Any]]
    gene_function: list[dict[str, Any]]
    medical_actions: list[dict[str, Any]]
    notes: list[str]
    how_to_read: str


@_open
class CasesOut(Out, total=False):
    cases: list[QuestionCase]


@_open
class ScoreOut(Out, total=False):
    example: str
    expected: int
    found: list[dict[str, Any]]
    missed: list[dict[str, Any]]
    extra: list[dict[str, Any]]
    near_misses: list[dict[str, Any]]
    forbidden_found: list[dict[str, Any]]
    unsupported_by_text: list[str]  # the CURIEs
    tp: int
    fp: int
    fn: int
    half_credit: float
    precision: float | None  # None when nothing was chosen
    recall: float | None  # None when the example expects nothing
    jaccard: float
    passed: bool
    note: str


@_open
class EvaluateOut(Out, total=False):
    examples: int
    errors: int
    passed: int
    precision: float
    recall: float
    f1: float
    lenient_recall: float
    forbidden_found: int
    unsupported_by_text: int
    recall_by_kind: dict[str, float]
    brain: str
    note: str
    per_example: list[dict[str, Any]]


@_open
class BenchmarkOut(Out, total=False):
    """normalize: accuracy_at_1 / accuracy_at_5 overall and by_kind, with example misses. full: precision,
    recall and F1 of document-level ID sets, per_document."""

    corpus: str
    split: str
    source: str
    documents_read: int
    mode: str
    phrases: int
    accuracy_at_1: float
    accuracy_at_5: float
    lookup_errors: int
    by_kind: dict[str, dict[str, Any]]
    misses: list[dict[str, Any]]
    documents: int
    precision: float
    recall: float
    f1: float
    per_document: list[dict[str, Any]]
    note: str


@_open
class ValidateOut(Out, total=False):
    ok: bool
    errors: list[str]
    warnings: list[str]
    ids: int
    ids_checked_live: int
    knowledge_dir: str


@_open
class SuiteOut(Out, total=False):
    available: bool
    files: list[dict[str, Any]]
    how: str
    online: str
    note: str


@_open
class ReadTestOut(Out, total=False):
    file: str
    function: str | None
    source: str


@_open
class RunTestsOut(Out, total=False):
    available: bool
    passed: bool
    summary: str
    output: str
    note: str


@_open
class KgxOut(Out, total=False):
    """KGX (Biolink) nodes and edges; every edge carries its provenance."""

    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]


@_open
class PhenopacketOut(Out, total=False):
    """A GA4GH Phenopacket v2 (lowerCamelCase JSON, as the schema's protobuf JSON is written)."""

    phenopacket: dict[str, Any]
    left_out: list[dict[str, str]]


@_open
class OmopOut(Out, total=False):
    """Rows of the OMOP CDM SOURCE_TO_CONCEPT_MAP table, plus biogrounder_id and domain_hint per row."""

    source_to_concept_map: list[dict[str, Any]]
    not_exported: list[dict[str, str]]
    note: str


@_open
class RunsOut(Out, total=False):
    runs: list[RunSummary]


@_open
class EntryOut(Out, total=False):
    entry: DictionaryEntry
    changed: bool
    share_hint: str  # improvements on this machine that could be shared with the project (share_improvements)


EntryFound = _from_model(
    DictionaryEntry, "EntryFound", "A dictionary entry; `effect` is set when it does not count, saying why.", effect=str
)


@_open
class EntriesOut(Out, total=False):
    entries: list[EntryFound]


@_open
class FeedbackOut(Out, total=False):
    recorded: list[DictionaryEntry]
    problems: list[str]
    run_status: str | None
    share_hint: str


@_open
class ConfirmOut(Out, total=False):
    run_id: str
    confirmed: int


@_open
class ExamplesOut(Out, total=False):
    examples: list[ExampleSummary]


@_open
class GuidelinesOut(Out, total=False):
    guidelines: list[Guideline]


@_open
class DeletedOut(Out, total=False):
    deleted: bool


@_open
class RemovedOut(Out, total=False):
    removed: bool


@_open
class SourceOut(Out, total=False):
    """A source's catalogue entry (knowledge/sources.yaml)."""

    id: str
    name: str
    adapter: str
    enabled: bool
    kinds: list[str]
    helps_with: str
    notes: str


@_open
class ProposalOut(Out, total=False):
    saved: str
    format_problems: list[str]
    submit_url: str
    next: str


@_open
class ShareOut(ProposalOut, total=False):
    """A proposal drafted from local improvements, or just `note` (and `counts`) when there is nothing to share."""

    counts: dict[str, int]
    review_first: str
    note: str


@_open
class ProposalsOut(Out, total=False):
    proposals: list[dict[str, Any]]
