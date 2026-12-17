# Reference

Every tool, command, field and setting. To get started, see the [README](../README.md); for how things
work and why, see [METHODS.md](METHODS.md).

- [Installing](#installing) · [Tools](#tools) · [Commands](#commands) ·
  [Exit codes](#exit-codes) · [A record of one run](#a-record-of-one-run) · [Configuration](#configuration)
- [Fields of an answer](#fields-of-an-answer) · [Literature connections](#literature-connections) ·
  [The outside text scan](#the-outside-text-scan)
- [Checks](#checks) · [The learning dictionary](#the-learning-dictionary) · [Exports](#exports)
- [Outside sources](#outside-sources) · [API keys](#api-keys) · [Models](#models)
- [The knowledge folder](#the-knowledge-folder) ·
  [Medical codes and identifiers](#medical-codes-and-identifiers) · [A shared server](#a-shared-server) ·
  [Container](#linux-container-podman)

## Installing

BioGrounder is on [PyPI](https://pypi.org/project/biogrounder/) and in the
[MCP Registry](https://registry.modelcontextprotocol.io/) as `io.github.djportUCD/biogrounder`. It needs Python
3.15 or newer.

```bash
uvx biogrounder status               # the latest release, nothing to install first
uvx biogrounder@latest status        # upgrade to a newer release
pip install -U biogrounder           # or with pip

# the latest code on main
uvx --from git+https://github.com/djportUCD/biogrounder biogrounder status
```

From a checkout, `uv sync` installs the exact versions in `uv.lock`:

```bash
git clone https://github.com/djportUCD/biogrounder.git
cd biogrounder
uv sync
uv run biogrounder status
```

## Tools

Every MCP tool is marked as read-only, recording or destructive, and as local or calling outside
services, so an MCP client can approve lookups automatically and ask before anything is deleted.
Every tool also publishes an **output schema** ([`outputs.py`](../src/biogrounder/outputs.py)), so a
client knows the shape of each answer in advance.

**Analyze** (use it)

| MCP tool | REST | Purpose |
|---|---|---|
| `status` | `GET /status` | Which model is active, knowledge counts, routes |
| `what_does_this_refer_to` | `POST /refer` | **Start here.** The grouped answer, or the context and steps for the calling AI |
| `analyze_text` | `POST /analyze` | The whole pipeline in one call, full detail (needs a server-side model) |
| `identify_ids` | `POST /identify` | IDs written in the text, and what each refers to |
| `find_literature_connections` | `POST /connections` | PubTator3 relations between a run's terms or a list of IDs |
| `find_literature_neighbours` | `POST /connections/neighbours` | One hop out from one ID in PubMed |
| `get_learning_context` | `POST /context` | Similar examples, guidelines and earlier verdicts for a text |
| `ground_terms` | `POST /ground` | Ranked live candidates for the concepts you give it |
| `lookup_term` | `GET /terms/{curie}` | Label, definition, synonyms, cross-references, obsolete status |
| `crosswalk_term` | `GET /crosswalk/{curie}?target=DOID` | Verified equivalents (MONDO ⇄ DOID, …) |
| `record_analysis` | `POST /runs` | Save an analysis the calling AI made; IDs verified, codes added |
| `record_check` | `POST /runs/{id}/check` | The calling AI's second look at the terms the text does not name; it finishes an `unfinished` run |
| `get_run`, `list_runs` | `GET /runs[/{id}]` | Past runs; `status=needs_review` is the review queue, `status=unfinished` the runs whose second check was not done |
| `list_sources` | `GET /sources` | The outside sources and which are on |
| `ask_source` | `POST /sources/{id}/ask` | Ask one source directly |
| `scan_text_with_sources` | `POST /sources/scan` | Run the text annotators over the whole text |
| `get_scan_result` | `GET /sources/scan/{scan_id}` | Collect a background scan (PubTator3 often takes 1–3 minutes) |
| `scan_many_texts` | `POST /sources/scan-many` | Queue many texts for the text scan in one job; each text's result is kept on its own. No model is asked |
| `complete_run_from_scan` | `POST /runs/{id}/scan` | Take a scan that finished after the analysis into its saved run: support, possibly missed terms and status are updated. No model is asked |
| `retry_failed_lookups` | `POST /runs/{id}/retry` | Ask again the outside lookups of a saved run that got no answer (see [what did not answer](#what-did-not-answer)). No model is asked |
| `request_api_key` | `GET /sources/{id}/key-help` | How a person turns on a source that needs a key |
| `learn_term` | `POST /learn` | Teach it: "*this phrase* means *this ID*" |
| `lookup_dictionary` | `GET /dictionary/lookup?phrase=…` | What the dictionary knows about a phrase |
| `check_support` | `POST /check/support` | Does each term's definition fit the text? |
| `check_consistency` | `POST /check/consistency` | Do the terms agree with curated knowledge? |
| `get_test_cases`, `score_answer` | `GET /check/cases`, `POST /check/score` | Answer the worked examples yourself and get scored |
| `validate_knowledge` | `GET /check/knowledge` | Check the knowledge files and every ID in them |
| `list_tests`, `read_test` | – | Read the published tests |
| `export_run_kgx` | `GET /runs/{id}/kgx` | A run as KGX / Biolink nodes and edges |
| `export_run_phenopacket` | `GET /runs/{id}/phenopacket` | A run as a GA4GH Phenopacket v2 |
| `export_run_omop` | `GET /runs/{id}/omop` | A run's codes as OMOP SOURCE_TO_CONCEPT_MAP rows |

**Refine** (make it better)

| MCP tool | REST | Purpose |
|---|---|---|
| `refine_feedback` | `POST /refine/feedback` | "For *this mention*, the right ID is X / Y was wrong, because …" |
| `refine_confirm_run` | `POST /refine/runs/{id}/confirm` | Mark a run correct; its mappings become `confirmed` |
| `refine_promote_to_example` | `POST /refine/runs/{id}/promote` | Turn a reviewed run into a worked example |
| `refine_add_example` / `_update_` / `_delete_` / `_list_` / `_get_` | `/refine/examples` | Manage worked examples |
| `refine_add_guideline` / `_remove_` / `_list_` | `/refine/guidelines` | Manage plain-language rules |
| `refine_list_dictionary` | `GET /refine/dictionary?status=learned` | Inspect the dictionary |
| `refine_review_entry` | `POST /refine/dictionary/review` | Confirm or reject a dictionary entry |
| `refine_remove_entry` | `DELETE /refine/dictionary` | Forget an entry |
| `refine_update_source` | `PATCH /refine/sources/{id}` | Turn a source on or off, or note what it is good or bad at |
| `refine_evaluate` | `POST /refine/evaluate` | Re-run every worked example and report precision and recall |
| `run_tests` | – | Run the offline tests and return the results |
| `run_benchmark` | – | Score grounding against BC5CDR or CRAFT (small samples) |
| `share_improvements` | – | Draft one proposal from what you improved locally |
| `propose_change`, `list_proposals` | – | Save a proposed fix and get a pre-filled GitHub issue link |

MCP prompts: `curate` (the full workflow for the calling AI, including the backward check),
`diagnose` (find out why an answer was wrong and propose a fix) and `review_queue` (work through
flagged runs).

The learning loop: **analyze → review the queue and learned entries → confirm or correct → promote
good runs to examples → evaluate.**

## Commands

Most commands print JSON. Run `biogrounder <command> --help` for its options.

| Command | What it does |
|---|---|
| `mcp`, `api` | Run the MCP server; run the REST API (which also serves `/mcp`) |
| `refer`, `analyze` | What a text refers to; the full pipeline (both need a server-side model for the full answer) |
| `identify` | IDs written in a text, resolved |
| `ground`, `lookup` | Candidates for one concept; details of one ID |
| `connect`, `neighbours` | Literature connections between IDs; one hop out from one ID |
| `check`, `consistency` | The backward check; do the terms agree with curated knowledge |
| `scan-many` | Queue many texts (files, or `--json` with a list) for the outside text scan in one job; each text's result is kept |
| `complete` | Take the finished outside text scan into a saved run, without asking the model again |
| `retry` | Ask again the outside lookups of saved runs that got no answer, without the model: `retry RUN_ID ...`, or `retry --all` for every saved run with one, and every `auto` run with possibly missed terms (it is sent to review) |
| `score`, `evaluate` | Score an answer against a worked example; score the server's model on all of them |
| `validate`, `schemas` | Check the knowledge files; write their JSON Schemas |
| `export` | A saved run as KGX, a GA4GH Phenopacket or OMOP rows |
| `benchmark` | Score grounding against BC5CDR or CRAFT |
| `share` | Draft one suggestion for the project from what you improved locally (nothing is sent) |
| `update-knowledge` | Add what the installed release has that your knowledge folder never had; nothing of yours is changed |
| `sources`, `ask` | The outside sources and which are on; ask one directly |
| `status`, `llm`, `keys` | Configuration; model providers and their models; API keys |

`ground` looks for a disease unless you give a `--kind`: `disease`, `phenotype`, `biological_process`,
`molecular_function`, `cellular_component`, `pathway`, `anatomy`, `cell_type`, `cell_line`, `chemical`, `gene`,
`organism`, `assay`, `medical_action`, `genotype`, `chromosome` or `other`.

### Exit codes

For a script that runs many texts: try again after 3 or 4, and not after 2 or 5 until something is changed.

| Code | Meaning | Try again? |
|---|---|---|
| 0 | Done. An extra that failed is said in the run's `notes` | |
| 1 | An unexpected error, or `validate` found errors | |
| 2 | Bad input: an unknown option or run, an empty text, a file that cannot be read | no |
| 3 | The model service failed, is busy, or did not answer in time | yes |
| 4 | An outside source failed. If an answer was printed, it is incomplete | yes |
| 5 | The model is not set up (no model, a missing or rejected key, an unknown model name), or will not take this text (too long, declined) | no |

With `analyze` and `refer`, code 4 means that a main search, an ID check or the lookup of an ID written in the text
got no answer (`incomplete: true` in the run). The answer is still printed and saved as a run. `retry` asks those
sources again without the model; with `retry`, code 4 means a source still did not answer.
Answers are printed to standard output, and errors to standard error. `biogrounder --help` lists the codes.

Codes 3 and 4 come from `analyze`, `refer`, `complete`, `retry`, `identify`, `ground`, `lookup`, `ask`, `connect`,
`neighbours`, `scan-many` and `llm models`. `check`, `consistency`, `score` and `evaluate` judge answers: they exit
with 0 when they could run, and say in their output what could not be checked.

### A record of one run

To see why an answer came out empty or wrong without running it again, ask for a record:

```bash
biogrounder analyze - --record < text.txt
```

`refer` and `complete` take `--record` too. For the MCP server and the REST API, set `BIOGROUNDER_RECORD=1`: every
analysis by a server-side model is then recorded. It is off otherwise. The record is
`runs/records/<run_id>.jsonl` in the knowledge folder, one JSON object a line, written as things happen, so a run
that failed has one too:

| `step` | What it holds |
|---|---|
| `start` | The text, BioGrounder's version and the model |
| `model` | One request to the model: `purpose` (`read`, `choose` or `check`), all that was `sent`, the `reply`, `model_asked`, `model_answered`, `usage` and `seconds`; or the `error` |
| `lookup` | One question to an outside source: `source`, what was `asked`, whether it `answered`, the number of `hits` and `seconds`; or the `error`. `answer_from` is `the source`, `memory` (asked before) or `a request already on its way` |
| `model_busy` | An OpenAI-compatible server answered that it is busy (`status` 429 or 503) and is asked again after `asked_again_after_seconds` |
| `text_scan` | The wait for PubTator3's text scan: `waited_seconds` after the model was done, and `seconds_since_sent`. From `complete`: its `outcome` and `waited_seconds` |
| `answer`, `end` | The status and how many terms got an ID; whether the run finished, or the error that stopped it |

`hits` counts what the source returned, before BioGrounder picks among it; the candidates it kept are in what was
sent for `choose`. A `lookup` at `/retrieve.cgi` with `status 404` means that the scan was not ready yet.

**A record holds the whole text and every model request, and is not deleted by itself.** It stays on your computer,
and keys are never in it. Of `BIOGROUNDER_LLM_EXTRA_BODY` it has the names of the fields, not their values. Delete
`runs/records/` when you are done.

## Fields of an answer

`get_run`, `record_analysis` and `analyze` give every field below. `what_does_this_refer_to` gives a shorter
answer grouped by category, where the ID is `id` and the equivalents are `equivalents`; pass its `run_id` to
`get_run` (`GET /runs/{id}`) for the rest.

Each annotation is one term with its ID:

| Field | Meaning |
|---|---|
| `mention`, `other_mentions` | The words of the text, and other words given the same ID |
| `kind`, `curie`, `label` | What sort of concept it is, its ID and its name. No `curie`: the phrase was left without an ID |
| `implied` | The text implies it and does not name it |
| `match_type` | `exact`, `broader`, `narrower`, `related` or `none` |
| `confidence`, `model_confidence` | The model's confidence; the second holds its own figure where a failed check lowered the first |
| `id_check` | `valid`, `replaced` (an obsolete ID gave way to its successor), `obsolete` or `unverified` |
| `text_support` | How the text names the term: `label`, `synonym`, `quote`, `annotator` (an outside annotator found it), `abbreviation` (only a short abbreviation of it, which may stand for something else), `mention` (only the words it was chosen for), `implied` or `none` |
| `backward_check` | The verdict when the term was read back from its definition |
| `codes`, `xrefs` | Codes in other systems; equivalent IDs |
| `related` | Curated links: the genes that cause a disease, a cell line's origin, treatments, and the GO terms core to the term's curated gene sets (`source: genesets`, with `gene_sets`, `gene_set_count`, `confidence` and `references`) |
| `counterpart_of` | The text's own species and gene, when the gene shown is its human or mouse counterpart |
| `other_counterparts` | The text's gene in the other species genes are searched in: as good a stand-in as the one shown, which a model picks between at random. Choose the one you need (the mouse gene for mouse models) |
| `rationale` | Why it was chosen |

The run around them has a `run_id` and a `status`:

| Status | Meaning |
|---|---|
| `auto` | Nothing needs a look |
| `unfinished` | Your AI app recorded the answer and has not yet given its second check. `awaiting_check` lists the IDs it is for (see [Finishing an answer](#finishing-an-answer)) |
| `needs_review` | See `review_reasons`: a doubtful ID, or no term got an ID |
| `reviewed` | A person confirmed or corrected it |

**Where the material comes from.** `source_organisms` lists what the method's own cells, tissue or other material
come from: the organisms they are taken from, the animals the method itself uses, and the cell lines it uses:

| Field | Meaning |
|---|---|
| `organism`, `quote` | The organism as the text names it, and the words of the text that say the material comes from it |
| `basis` | `stated`: the text names the organism. `cell line`: the method uses a cell line, and the species is the one its Cellosaurus record gives (`cell_line`) |
| `curie`, `label` | Its NCBITaxon ID, when one names it |
| `quote_in_text` | `false` when those words are not in the text word for word; a note says so too. Words that are apart in the text are given as spans joined by "…", and each must be there |
| `spans_not_in_text` | The spans that are not in the text, when `quote_in_text` is `false` |

A note also says when the words do not name the organism. Common words for a laboratory species ("murine", "mice",
"porcine", "Homo sapiens") mean that species; another organism gets the ID a search names exactly. Each species is
listed once. A correction to a cell line changes the species taken from it.

`source_organism` says it in a word: `stated`, `from a cell line`, `not stated` or `not judged` (a run from before
0.3.7, or a reading that did not give it). An organism or cell line the method replaces ("replaces the mouse test",
"replaces the A549 assay") or that only a reagent comes from ("anti-mouse IgG") is not a source. In client mode, pass
`source_organisms` to `record_analysis` (`[]` when the text does not say; a cell line with an empty `organism`).

When the source is given, it alone decides which species' genes count as the text's own for `counterpart_of`.

### What did not answer

`failed_lookups` lists each outside lookup that got no answer, and `failed_sources` names those sources once each:

| Field | Meaning |
|---|---|
| `source` | The service, by its ID in `biogrounder sources`: `ols`, `mygene`, `monarch`, `pubtator`, `bioportal`, ... |
| `step` | What it was for (below) |
| `about` | The phrase, ID or text it was asked about |
| `error`, `missing` | What went wrong, and what may be missing from the run because of it |
| `redo` | `retry`: `biogrounder retry` asks again without the model. `analyze again`: only a new analysis can use the answer |

| `step` | `redo` |
|---|---|
| `search` (a main search), `helper search`, `shorter-phrase search`, `counterparts` | `analyze again` |
| `id check`, `kind check`, `equivalent IDs`, `codes and links`, `curated links`, `ID in text`, `source organism`, `text annotator`, `text scan`, `literature connections` | `retry` |

`incomplete` is `true` when a `search`, an `id check` or an `ID in text` failed, so an ID may be missing or not the
best one. A retry answers with what is `answered` now, what is `still_failing` (try later), what
`needs_new_analysis`, and what is `no_longer_in_run` (a person corrected that term since). What the model chose is
kept. In a run a person reviewed, the review stands: an ID they confirmed is not changed, and what checking it again
found is said in `notes`. A text scan failure stays listed while no text annotator is active. Runs from before 0.3.8
have `failed_lookups: null`; `retry` says so, and `complete` and `connect --run` keep their notes.

With several runs, or `--all`, a run that cannot be read is listed under `errors` and the others are still retried.

**What made a run.** Each run names its `biogrounder_version`, its model (`brain`, and `model_served` as the server
named it) and a `knowledge_fingerprint` with five parts: `config`, `sources`, `guidelines`, `examples` and
`dictionary`. `biogrounder status` shows the same for now, so a text needs doing again when a part you care about
differs. Comments and layout do not count. `dictionary` covers only what a person confirmed or rejected, since runs
add learned entries all the time; a correction changes it for every run, though it matters only to texts with that
phrase. Runs from before 0.3.7 have neither.

`notes` holds what is worth knowing without being a reason for review, such as a phrase left without an
ID. A note that starts with `lookup failed:` or `literature connections:` names a source that did not answer and
what may be missing. `find_literature_connections` for the run asks PubTator3 again, and takes its note back when
it answers. `possibly_missed` lists terms the outside text annotators found that the answer does not have, and
sends the run to review: a person should look, as most are real terms the answer left out. A term the run has
under another ID (an equivalent or a code) is not listed.

A cell line's origin is what Cellosaurus records. A site it was `derived from` has a `site_type`:
`Metastatic` means the line grew from a metastasis found there (BeWo, a placental line, from one in the
brain), not from that tissue.

## Literature connections

`find_literature_connections` takes a saved run or a list of IDs. How matching works, and how far to trust
it, is in [METHODS.md](METHODS.md#literature-connections).

| Field | Meaning |
|---|---|
| `connections` | Pairs with a `relation`, the number of `publications` and, for the strongest, `example_papers`. A term PubTator3 was matched to by name only has `matched_by: name` under `entities` |
| `directed` | `true` when the subject acts on the object: a chemical on a gene, variant or disease |
| `variant_links` | For each rs number, the diseases and chemicals most papers link it to. Background: the text need not name them. A `note` says why there are none |
| `not_covered` | Kinds PubTator3 does not have (GO processes, anatomy) |
| `not_mapped` | Terms PubTator3 has no entry for |
| `warnings` | Terms or pairs PubTator3 did not answer for |
| `skipped_over_limit` | Terms beyond `max_entities` |
| `below_min_publications` | How many relations had too few papers to show |

Settings, under `literature` in `config.yaml`:

| Setting | Default | Meaning |
|---|---|---|
| `connections_in_analysis` | `true` | Add connections to every server-side analysis |
| `max_entities` | 8 | Terms connected per text: genes, chemicals and diseases first, variants last |
| `min_publications` | 3 | Fewest papers for a relation to be shown |
| `papers_for_top`, `papers_per_connection` | 5, 3 | How many connections get example papers, and how many each |
| `max_variants`, `links_per_variant` | 3, 3 | Variants looked up, and diseases and chemicals for each; 0 in either turns `variant_links` off |

**One hop out.** `find_literature_neighbours` lists the strongest gene, disease or chemical neighbours of one
ID (genes, unless you say which kind):

- What treats cystic fibrosis? `biogrounder neighbours MONDO:0009061 --kind chemical --relation treat`
- What does cinnamaldehyde act on? `biogrounder neighbours CHEBI:16731 --kind gene`

## The outside text scan

PubTator3's text annotator reads your text as a second opinion. It is a queue: one to three minutes a job.
The text (its first 20,000 characters) is sent to NCBI. To never send one, set `enabled: false` for
`pubtator_text` in `sources.yaml`.
[Why it works this way](METHODS.md#the-outside-text-scan).

| You want to | Use |
|---|---|
| Scan one text | `scan_text_with_sources`; then `get_scan_result` while the status is `running` |
| Scan a batch, in one job | `biogrounder scan-many a.txt b.txt …`, `--json texts.json`, or `scan_many_texts` |
| Take a finished scan into a saved run | `biogrounder complete RUN_ID`, or `complete_run_from_scan` |

**A batch, start to finish.** Only the middle step asks a model:

```bash
biogrounder scan-many texts/*.txt        # run it again while it says "running"
biogrounder analyze - < texts/a.txt      # each analysis now finds its scan at once
biogrounder complete RUN_ID              # for a run that went out before its scan was kept
```

- `--json` takes a list of texts, or of objects with a `text`. A pattern such as `texts/*.txt` also works in
  PowerShell and cmd. One call takes up to 200 texts.
- `--wait` is how long the command waits for answers. Sending is always finished first.
- `running` means a job is still out: run the same command again. Texts already scanned or queued are not
  sent twice.
- `failed` means some texts were not queued, or their job was refused or lost; each says why. A job the
  service does not know after four times `max_wait_seconds` is given up, and its texts go out on the next
  call.
- `complete` sets `annotator` support on chosen terms the scan found, lists the others as
  `possibly_missed`, and updates the status. The chosen IDs and their confidence do not change. Nothing is
  learned, except from a term of an `unfinished` run that no longer needs its check. While the scan is running the run is left as it is.

| Setting | Where | Default | Meaning |
|---|---|---|---|
| `scan_wait_seconds` | `config.yaml`, `literature` | 120 | Seconds an answer waits for the scan, counted from the start of the analysis |
| `scan_in_analysis` | `config.yaml`, `literature` | `true` | `false`: an analysis never queues a scan and only uses one that is kept |
| `keep_days` | `sources.yaml`, `pubtator_text` | 7 | How long a result is kept in `runs/scans/` (an empty one, for a day). Remove that folder to scan anew |
| `batch_characters` | `sources.yaml`, `pubtator_text` | 100,000 | About how much text goes into one job |
| `max_wait_seconds` | `sources.yaml`, `pubtator_text` | 240 | Seconds one job is waited for |
| `bioconcept` | `sources.yaml`, `pubtator_text` | `All` | Or one of `Gene`, `Disease`, `Chemical`, `Species`, `Mutation` |

## Checks

| Check | What it asks | Tool · REST · CLI |
|---|---|---|
| **The ID exists** | Every ID is looked up at its source. Obsolete IDs are replaced by their successor; An ID its source does not have is dropped. If the source does not answer, the ID is kept as `unverified` (`id_check`). | automatic |
| **It may be used** | A term its ontology marks as not for annotation, usually as too general (GO's `gocheck_do_not_annotate`: "cellular process"), goes to review. | automatic |
| **It is the right kind** | A term must come from its kind's branch: GO's process, function or cell location branch; for a phenotype, HP's Phenotypic abnormality or Clinical modifier (onset, course, severity). A GO term of another branch is listed as the kind it is, with a note; an HP term outside both (a mode of inheritance, a frequency) goes to review. | automatic |
| **The label fits the ID** | In client mode, a `label` given with an ID in `record_analysis` must be the term's label or a synonym (for a gene, its symbol or name). One that is not goes to review: the ID may have been mistyped into another real one. | automatic |
| **The text supports it** | Is the term's label, a synonym or the quoted evidence in the text (`text_support`)? Weaker support: an outside annotator found the same ID, only a short abbreviation of the term is there ("p38" is a synonym of POLDIP2 too; a gene's official symbol, or a cell line's name, counts in full), or only the words it was chosen for are there (side by side, or across a list: "Th17 differentiation and response" supports "Th17 response"). A term with none of these goes to review, unless it was implied. | automatic |
| **The definition fits** | Each term's definition and synonyms are read against the text: exact, broader, narrower, related or unsupported. Every quote must appear word for word. Done for the terms the text does not name, or names only by a short abbreviation (`backward_check`): by a server-side model during the analysis, or by your AI app, whose answer is `unfinished` until then; on request for all of them, with their parents. | automatic · `record_check` · `check_support` · `POST /check/support` · `check` |
| **The terms agree** | Phenotypes against the disease's or gene's curated profile (Monarch); genes against GO functions (QuickGO); treatments against MAxO annotations. | `check_consistency` · `POST /check/consistency` · `consistency` |
| **Against a gold answer** | Precision, recall and F1 against the worked examples, which also list forbidden answers. A parent or child of the right term gets half credit. Also says whether the model's confidence told right terms from wrong ones. | `refine_evaluate`, or `get_test_cases` + `score_answer` |
| **Against expert curators** | Accuracy on BC5CDR and CRAFT, two public corpora annotated by experts | `run_benchmark` · `benchmark` |
| **The knowledge files are sound** | The schema, contradictions, and every ID in every file. Runs in CI and weekly. | `validate_knowledge` · `GET /check/knowledge` · `validate` |

For example, for Duchenne muscular dystrophy with proximal muscle weakness, skeletal muscle atrophy, motor
delay and obesity, `check_consistency` reports that 3 of the 4 phenotypes are among the 39 Monarch has curated
for the disease. Obesity matches nothing close, so it is worth a second look. Missing curation isn't evidence
against a term; it may just not be curated yet.

Settings in `config.yaml`: `review_threshold`; `review_ungrounded` (`true` sends a run to review when any
phrase has no ID); `check_unnamed_terms` (`false` skips the backward check, which costs one model call for a
text with unnamed terms, and no new run is held as `unfinished`; one held before is freed the next time it changes);
`check_timeout_seconds` (a limit for that call; past it the answer stands unchecked
and a note says so); `not_for_annotation` (the subsets that mean "do not annotate with this"; `[]` turns the check
off); `kind_branches` (for each kind and prefix, the term its terms must come under; `{}` turns the check off);
`review_possibly_missed` (`false`: a term the annotators found and the run does not have is listed, not sent to
review).

### Finishing an answer

In `client` mode your AI app reads the text and chooses the IDs. When the text does not name some of them,
`record_analysis` saves the run as `unfinished` and gives those terms in `to_check`, each with its definition. The AI
judges them again and sends a verdict for each to `record_check`:

```json
{"run_id": "…", "verdicts": [{"curie": "HP:0001324", "relation": "exact",
  "evidence_span": "lose muscle strength", "explanation": "Reduced strength is what the term means."}]}
```

| Verdict | What happens |
|---|---|
| `exact` | The term stands |
| `broader` | The term stands and is marked as broader than the phrase |
| `narrower`, `related`, `unsupported` | Its confidence is lowered (to at most 0.5, 0.3, 0.3) and the run goes to review |

- `exact` and `broader` need the words of the text that say it, copied exactly, unless the term was marked as implied.
- A verdict stands once given. `not_taken` lists those that were not accepted, and why.
- A term whose source did not answer takes no verdict, as there is no definition to judge by. Run
  `retry_failed_lookups` first.
- The run is finished when no term is waiting. A person's correction or confirmation finishes it too, and so does a
  text scan that finds the term. Nothing is learned from a term before that.
- A run that is already in review stays `needs_review`; `awaiting_check` still lists what was not checked.
- REST works the same: `POST /runs`, then `POST /check/support` for the definitions, then `POST /runs/{id}/check`.

### Reading the confidence report

`evaluate` and `benchmark --mode full` say under `confidence` whether confidence means anything for your model:

- `separation`: the chance that a right term had a higher confidence than a wrong one. 1.0 is perfect, 0.5 is a
  coin toss. `reading` says it in a sentence.
- `after_check`: the same once a failed backward check has lowered the confidence, so you can see what the check
  added.
- The same split by `text_support` and by `backward_check`.

The bundled worked examples judge too few terms to say; a benchmark run in full mode judges many more.

### Benchmarks

`biogrounder benchmark bc5cdr` (or `craft`) downloads the corpus once and scores grounding against the curators'
choices. The default `--mode normalize` grounds each annotated phrase on its own, without a model, and reports
accuracy at 1 and 5; `--mode full` compares whole-document ID sets with a server-side model. Use `--mentions`
and `--docs` for larger samples. [What the results show](METHODS.md#benchmarks).

## The learning dictionary

Each entry in `knowledge/dictionary.yaml` looks like this:

```yaml
- phrase: leptin gene
  curie: NCBIGene:16846
  status: learned        # confirmed | learned | rejected
  source: usage          # curator | usage (a confident run) | ai (added with learn_term)
  kind: gene
  label: Lep (mouse): leptin
  count: 3               # times seen; learned entries get stronger as this grows
```

| Status | Comes from | Effect on ranking |
|---|---|---|
| `confirmed` | A person (`refine_feedback`, `refine_confirm_run`, `refine_review_entry`) | Strong boost; always beats anything learned |
| `learned` | A confident analysis, or an AI calling `learn_term` | Boost, larger for identical wording and a higher `count` |
| `rejected` | A person | Strong penalty; never overwritten by learning |

Only exact, named matches with confidence of at least `learning.min_confidence` (default 0.85) that were not
flagged for review are learned, and only when the phrase differs from the label. Review them with
`refine_list_dictionary status=learned` and `refine_review_entry`. `learning.auto_learn: false` turns learning
off.

**Short abbreviations** ("AD", "p38", "IL-6": one word of up to six letters and digits, with a capital after the first
letter or with a digit) are learned only from a person, because they mean something else in the next text. So are phrases
that add nothing to one ("AD patients", "the p38 gene"). Tell your AI what one means
(`refine_feedback` without a `run_id`), or confirm a run that has it. One learned by an earlier release stays in the
file and has no effect until a person confirms it. `lookup_dictionary` says so under `effect`. The names of cell lines and chromosome bands are learned as before.

A correction to one of several phrases that share an ID changes that phrase alone. A correction whose ID
cannot be found or checked is not made: the run stays in the review queue and says why.

## Exports

A saved run can be exported three ways (CLI: `biogrounder export RUN --format kgx`, `phenopacket` or `omop`):

- **Knowledge graph** (`export_run_kgx`): [KGX](https://github.com/biolink/kgx) nodes and edges in
  the [Biolink Model](https://biolink.github.io/biolink-model/). Every edge records where it came
  from: curated (Monarch, MAxO), text-mined (PubTator3) or read by the model (flagged
  `ai_generated`). Two different statements about the same pair of terms are two edges; the second has `#2`
  after its id.
- **GA4GH Phenopacket v2** (`export_run_phenopacket`): the phenotypes with their supporting words as
  evidence, diseases, candidate genes, medical actions and the organism. It describes the text, not a
  patient. Anything that can't be exported cleanly is listed in `left_out`.
- **OMOP CDM** (`export_run_omop`): one `SOURCE_TO_CONCEPT_MAP` row per code in an OMOP vocabulary
  (SNOMED, ICD10CM, MeSH, HPO, …). The OHDSI vocabularies are licensed per user, so concept IDs are
  0 until you pass `--athena <folder>` with your own [Athena](https://athena.ohdsi.org) download.

## Outside sources

OLS and MyGene.info are always searched. Each concept is also sent to the helpers that cover its
kind. A helper can only add IDs from ontologies that kind allows, or IDs it is the authority for
(such as Reactome pathways), and every chosen ID is still verified. A candidate several sources find
lists them all (`source: ols,mydisease,monarch`) and ranks higher.

| Source | Helps with | Key |
|---|---|---|
| `ols` (EMBL-EBI Ontology Lookup Service) | Every ontology: search, term details, cross-references | none |
| `mygene` (MyGene.info) | Genes in any species → NCBI Gene, with HGNC / MGI / OMIM / Ensembl / UniProt | none |
| `uniprot_names` (UniProt) | A protein's name → the gene that makes it ("IFN-gamma" → IFNG), where the gene search has no match | none |
| `mydisease` (MyDisease.info) | Diseases → MONDO; reverse lookups from OMIM / Orphanet / ICD / MeSH / UMLS | none |
| `monarch` (Monarch Initiative) | Second opinion on diseases and phenotypes | none |
| `mychem` (MyChem.info) | Chemicals, drug names and CAS numbers → ChEBI, with PubChem / DrugBank | none |
| `myvariant` (MyVariant.info) | Variants (rsIDs) → gene and ClinVar conditions | none |
| `reactome` | Signalling and metabolic pathways → `Reactome:R-HSA-…` | none |
| `cellosaurus` (SIB Cellosaurus) | Named cell lines (A549, HepG2, HeLa) → `Cellosaurus:CVCL_…`, with species, tissue and the donor's disease | none |
| `ncbi_taxonomy` (NCBI E-utilities) | Organisms by common name ("bovine", "zebrafish") → NCBITaxon | optional |
| `ncbi_orthologs` (NCBI Datasets) | Which human or mouse gene is the counterpart of a rat, pig, dog or zebrafish gene; labels a gene as the counterpart when the text's species is not searched. Also adds the mouse gene to a text about mice when only the human one has the name, and the other way round | none |
| `pubtator` (NCBI PubTator3) | How papers name genes, diseases and chemicals; **literature connections**, also of variants (rsIDs) | none |
| `pubtator_text` (PubTator3 annotator) | Tags genes, diseases, chemicals, species and variants in your text (slow; runs in the background) | none |
| `bioportal` (NCBO BioPortal) | 1,000+ ontologies, and a fast **text annotator** | **required** (free) |
| `uniprot` | The proteins themselves (`UniProtKB:`), of any species. Off by default; a template for adding any JSON API | none |
| `quickgo` (EMBL-EBI QuickGO) | Is a gene annotated to a GO function (including curators' NOT)? | none |
| `maxo_annotations` (Monarch, MAxO) | Curated treatments and diagnostics for a disease, with a PMID | none |
| `dismech` (Monarch DisMech) | A disease's mechanism page and the papers it cites | none |
| `genesets` (Monarch genesets) | The GO processes and cell parts core to the curated gene sets of a disease, cell type, phenotype or chemical, with the gene sets and PMIDs. Comes with BioGrounder; nothing is downloaded | none |
| `namo` (Monarch NAMO) | Non-animal model systems: organoids, organ-on-chip, cell-free assays, in-silico models → `namo:` IDs (downloaded daily, searched locally) | none |

Each entry in [`knowledge/sources.yaml`](../knowledge/sources.yaml) says in plain words what the source
is good and bad at, which kinds of concept it covers, its rate limits and its terms. The AI reads it
with `list_sources` and can call `ask_source` itself when a concept is hard to ground. To add a JSON
REST API, copy the `uniprot` entry and describe its URL and fields.

Each has a rate limit in `sources.yaml`, and the client caches results, limits concurrency and retries. A main
search or an ID check that still fails is reported, and the run is flagged for review. A helper
that fails is named in the run's `notes`, with what may be missing. One that answers in part gives what it found,
and the rest is named the same way.

## API keys

**Keys are never typed into the AI chat.** When a source needs a key, the `request_api_key` tool
tells the AI to ask you to run a command in your own terminal:

```bash
biogrounder keys set bioportal     # asks for the key with hidden input
biogrounder keys list              # which sources have a key, and where (never the key)
biogrounder keys remove bioportal
```

Keys are kept in your system's credential store (macOS Keychain, Windows Credential Manager,
GNOME Keyring or KWallet). Where there is none, such as a headless Linux server, they go in
`~/.biogrounder/keys.json`, readable only by you. An environment variable named in `sources.yaml`
(such as `BIOPORTAL_API_KEY`) takes precedence. Each key is sent only to its own service and is never
logged, returned from a tool or stored in the repository.

## Models

- **Claude** goes through the official Anthropic SDK, with structured outputs, adaptive thinking and
  prompt caching. The default model is `claude-opus-5-5`.
- **Every other provider** goes through the OpenAI-compatible chat API, asking for JSON that matches
  a schema, with fallbacks for servers that don't support that.
- **Every answer is validated.** A wrong one is sent back once with the errors to fix.
- **Small local models make more mistakes.** Run `biogrounder evaluate` to see how a model scores on
  the worked examples before relying on it.

vLLM's default port, 8000, is also the REST API's, so start vLLM with `--port 8001` (the `vllm`
preset expects that). If the chosen model isn't available, the server still starts, and `status`
says what is missing.

`biogrounder llm list` shows the providers, the stored keys and which is in use; `biogrounder llm models` lists what
the chosen one offers, without spending tokens. For a local model, start its server and load a model first: the
loaded one is used unless `BIOGROUNDER_MODEL` names another.

## The knowledge folder

On first use the starter knowledge is copied to `~/.biogrounder/knowledge`, where your saved runs and learned
terms are kept too:

| File | What it is | How it's used |
|---|---|---|
| `examples/*.yaml` | Worked examples: a text and what a good answer looks like | The most similar are shown to the model as examples |
| `guidelines.yaml` | Plain-language rules ("mouse phenotypes go to MP") | Shown to the model on every request |
| `dictionary.yaml` | The learning dictionary: "this phrase → this ID" | Ranking priors and precedent, *not* a lookup table |
| `sources.yaml` | The outside APIs: what each is good for, keys, terms of use | Read by the AI with `list_sources`; edit to add or turn off a source |
| `config.yaml` | Ontologies per kind of concept, medical code systems, ID patterns, thresholds | Edit to add an ontology, code system or kind of ID, with no code changes |

A release never overwrites what you changed or puts back what you removed. What it *adds* reaches the folder:
new guidelines and examples are written into it once, and new sources and settings are read from the release.
`biogrounder status` shows what arrived. To turn a new source off, give it `enabled: false` in `sources.yaml`.

A folder you keep somewhere else (`BIOGROUNDER_KNOWLEDGE_DIR`) is left exactly as it is until you run
`biogrounder update-knowledge` in it; `--dry-run` shows what it would add. Until then it also lacks the sources
newer releases use. A new or empty folder (no `config.yaml` or `sources.yaml`) is first given the release's
files, as the home folder is, and from then on follows the new sources and settings of later releases.

## Medical codes and identifiers

Every answer has a `codes` block. For Duchenne muscular dystrophy:

```json
{"MONDO": ["0010679"], "OMIM": ["310200"], "ICD-10-CM": ["G71.01"], "MeSH": ["D020388"],
 "UMLS": ["C0013264"], "SNOMED CT": ["..."], "Orphanet": ["..."], "NANDO": ["..."]}
```

Diseases get their codes from MONDO and the Monarch Initiative, which also adds curated causal links (the genes
that cause a disease, the diseases a gene causes). Genes get NCBI Gene, HGNC / MGI, OMIM, Ensembl and UniProt IDs
from MyGene.info.

**IDs already in the text.** `identifier_patterns` in `config.yaml` lists the patterns it
recognises and how to resolve each one. ICD-10 sub-codes fall back to their parent code (the answer
says so), and CAS numbers must pass their check digit. To recognise a new kind of ID, add a pattern.

## A shared server

`biogrounder api` serves MCP at `/mcp` as well as the REST API, so MCP clients can connect to
`http://localhost:8000/mcp`. To serve MCP on its own:

```bash
BIOGROUNDER_ROUTES=analyze biogrounder mcp \
  --transport streamable-http --host 0.0.0.0 --port 8765
```

The server only answers requests addressed to an allowed host name (localhost by default; add yours
with `BIOGROUNDER_ALLOWED_HOSTS`), and refuses requests sent by web pages on other sites. This
protects against DNS rebinding.

**Running it for others:** the refine tools and learning write files. On a shared server, expose only
`analyze`, or set `BIOGROUNDER_ADMIN_TOKEN` (needed by `/refine/*`, and by `/mcp` while the refine
route is on), and consider `auto_learn: false`. The stand-alone MCP server warns at start-up if it
would expose the refine tools beyond this computer without a token.
For more than a token, put it behind a reverse proxy.

## Linux container (Podman)

The repository's `Containerfile` builds a Debian image that runs as an unprivileged user and installs
exactly the versions in `uv.lock`. Build and run it with [Podman](https://podman.io/):

```bash
podman build -t biogrounder .
podman run --rm -p 8000:8000 -e BIOGROUNDER_BRAIN=anthropic -e ANTHROPIC_API_KEY=... \
  -e BIOGROUNDER_ADMIN_TOKEN=change-me biogrounder
podman run --rm -p 8765:8765 biogrounder \
  biogrounder mcp --transport streamable-http --host 0.0.0.0 --port 8765
```

To keep learned entries and saved runs between containers, mount the knowledge folder (with
rootless Podman, add `--userns=keep-id`):

```bash
podman run --rm -p 8000:8000 --userns=keep-id -v ./knowledge:/app/knowledge:Z \
  -e BIOGROUNDER_ADMIN_TOKEN=change-me biogrounder
```

Pass API keys as environment variables, never inside the image. To use a model on the host, add
`-e BIOGROUNDER_BRAIN=ollama -e BIOGROUNDER_LLM_URL=http://host.containers.internal:11434/v1`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `BIOGROUNDER_BRAIN` | `client` (`anthropic` if `ANTHROPIC_API_KEY` is set) | Who reasons: `client`, or a provider (see [Any LLM](#models)) |
| `BIOGROUNDER_MODEL` | `claude-opus-5-5` for Claude; the loaded model locally | The model at that provider |
| `BIOGROUNDER_LLM_URL` | the provider's usual address | Base URL of an OpenAI-compatible server |
| `BIOGROUNDER_LLM_KEY` | – | Key for an `openai-compatible` server, if it needs one |
| `BIOGROUNDER_MAX_TOKENS` | – | Output token limit for OpenAI-compatible servers |
| `BIOGROUNDER_LLM_TIMEOUT` | `300` | Seconds to wait for an OpenAI-compatible server's answer to one request (`0`: no limit). A model that runs past it is reported as slow ("did not answer within 300 s"), not as unreachable; raise it for a slow model. One step can ask twice, when the first answer was not valid. A server that says it is busy (429 or 503) is asked up to three times |
| `BIOGROUNDER_LLM_EXTRA_BODY` | – | A JSON object of further request fields for an OpenAI-compatible server, sent with every request. They differ by server and model, for example `{"reasoning_effort": "low"}`. It is never saved or logged; it cannot set `model`, `messages`, `response_format` or `stream` |
| `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`), `OPENAI_API_KEY`, `GEMINI_API_KEY`, `MISTRAL_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`, `TOGETHER_API_KEY` | – | Provider keys (or store them with `keys set <provider>`) |
| `BIOGROUNDER_EFFORT` | `high` | Claude's reasoning effort: `low` / `medium` / `high` / `xhigh` / `max` |
| `BIOGROUNDER_FALLBACKS` | `default` | If Claude declines a request, retry on a fallback model; `off` disables this |
| `BIOGROUNDER_KNOWLEDGE_DIR` | `./knowledge`, else the checkout's, else `~/.biogrounder/knowledge` | Where examples, guidelines, the dictionary and runs live |
| `BIOGROUNDER_BENCHMARK_DIR` | `~/.biogrounder/benchmarks` | Where downloaded benchmark corpora are kept |
| `BIOGROUNDER_ROUTES` | `analyze,refine` | Which routes to expose; use `analyze` on a public server |
| `BIOGROUNDER_ADMIN_TOKEN` | – | If set, `/refine/*` (and `/mcp` when the refine route is on) need `Authorization: Bearer <token>` |
| `BIOGROUNDER_ALLOWED_HOSTS` | `localhost`, `127.0.0.1`, `[::1]` (any port) | Host names the HTTP server answers, comma-separated (`name:*` for any port; `*` for any host, only behind a proxy that checks it) |
| `BIOGROUNDER_OLS_URL` | EBI OLS4 | A local OLS instance, if you run one |
| `BIOGROUNDER_MYGENE_URL` | `https://mygene.info/v3` | Another MyGene.info instance |
| `BIOGROUNDER_HTTP_TIMEOUT` | `30` | Seconds before an outside service is given up on (each is retried first) |
| `BIOGROUNDER_RECORD` | off | `1`: keep [a record](#a-record-of-one-run) of every analysis by a server-side model |
| `BIOPORTAL_API_KEY`, `NCBI_API_KEY` | – | Keys for outside sources (or store them with `keys set`) |

The rest is in the knowledge folder: `config.yaml` (learning, literature, checks, code systems, ID patterns,
`gene_species`) and `sources.yaml` (each outside source and its settings). Both files explain every setting.
