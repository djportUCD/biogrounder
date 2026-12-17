# How this project is tested

Everything here is public so you can see how answers are checked, find gaps, and suggest better
tests. Suggestions are welcome as issues ("New test case" or "Proposed change") or pull requests.

There are four layers. The first two run on every push; the third runs on every pull request that
touches `knowledge/` and once a week; the fourth runs whenever you ask.

| Layer | What it checks | How to run it |
|---|---|---|
| **Offline tests** (`tests/`) | The pipeline's logic, against recorded answers from the outside services | `pytest -m "not live"` |
| **Knowledge file format** | Every example, dictionary entry and guideline parses; no misspelt fields; nothing both expected and forbidden | `biogrounder validate --offline` |
| **Knowledge IDs, live** | Every ID in the knowledge files exists, is not obsolete, and carries the label written next to it | `biogrounder validate` |
| **Against public corpora** | Grounding against expert-annotated BC5CDR and CRAFT, by kind, with the misses | `biogrounder benchmark bc5cdr` / `craft` (downloads once; no model needed) |
| **Answer quality** | How well a model grounds the worked examples: what it must find, what it must not, how near its misses are | `biogrounder evaluate` (server-side model) or `get_test_cases` + `score_answer` (any AI app) |

Live tests (`pytest -m live`) ask the real services and are run by hand, because those services
sometimes go down. When a service returns a 5xx error, the test is skipped rather than failed.

## The test files

| File | What it covers |
|---|---|
| `tests/conftest.py` | The recorded outside services: a miniature OLS, MyGene, MyDisease, Monarch, MyChem, Reactome, NCBI, PubTator3 and BioPortal, plus a fake Claude API. Read it to see exactly what data each test sees. |
| `test_core.py` | The pipeline end to end with a fake model: invented IDs are dropped, the dictionary learns, feedback and examples work. |
| `test_validation.py` | The checks below: text support, obsolete IDs, scoring, the backward check, knowledge validation, proposals. |
| `test_connections.py` | Literature connections in both directions: mapping IDs to PubTator, direction, merging, evidence floors. |
| `test_refer.py` | `what_does_this_refer_to`, identifiers written in text, medical codes, Monarch links. |
| `test_sources.py` | Each outside-source adapter. |
| `test_llm.py` | Any LLM as the server-side model: provider settings, structured-output fallbacks, validation and retry. |
| `test_servers.py` | The MCP server and the REST API, including `/mcp` inside the API and every tool's annotations. |
| `test_hardening.py` | Failure modes: an outage never looks like "no such term", proposals stay in their folder, the host and token guards, full curated profiles, honest scoring. |
| `test_outputs.py` | Calls every MCP tool (and the model-only paths with a fake model) and checks each answer passes through the tool's published output schema unchanged; fails if a tool is not covered. |
| `test_exports.py` | Phenopacket and OMOP exports, including filling OMOP concept IDs from an Athena download. |
| `test_namo.py` | The NAMO source: model systems found, abstract classes not offered, answers verified. |
| `test_variant_links.py` | Variants in literature connections: matched by the exact rs number only, two names of one relation merged, what is listed first, links beyond the text kept apart, variants never pushing out other terms, and PubTator3 or MyVariant.info failing. |
| `test_no_ids.py` | An answer in which no term got an ID goes to the review queue with a reason, whether the server's model or the calling AI read the text; a later scan updates the reason, a correction adds the term that was missed, and a person's review stands. |
| `test_benchmarks.py` | Reading BC5CDR and CRAFT (both annotation formats) and scoring against the experts' IDs, from miniature copies; spelling variants and exact-synonym search. |
| `test_check_upstream.py` | The upstream watch's link check: which links count (not code, not API bases), that only a chain of permanent redirects counts as moved, and that `--fix` rewrites exactly the links it checked, keeping punctuation and leaving longer URLs and code alone. |
| `test_share.py` | Giving back: local improvements (person-confirmed entries, learned ones seen twice, new examples and guidelines) become one proposal with no local paths in it; the repository folder itself points to a pull request; teaching tools add `share_hint`. |
| `test_check_forks.py` | The weekly fork watch lists only forks ahead of `main`, and fork authors' text can neither mention anyone nor break out of its code span. |
| `test_trial_fixes.py` | What a 20-text trial with a hosted open model turned up: describing words that hid a term, the text-support check, cell lines, the same ID twice, a gene shown for another species, model-specific request fields, and the limit on waiting for a slow source. |
| `test_confidence.py` | The backward check of terms a text does not name, the confidence report, and a knowledge folder that follows a newer release without losing its owner's changes. |
| `test_scan_and_merge.py` | Two phrases given one ID are each learned, shown, checked and confirmed; a text is sent to PubTator's queue once, a job an earlier run sent is collected, and a passing error does not end the scan; odd states of the record a release-following folder keeps. |
| `test_rerun_fixes.py` | What a second trial of the same 20 texts turned up, on a slow hosted model: a phrase said across a list ("Th17 differentiation and response"), a cell line's metastatic site, a slow model reported as unreachable, a time limit for the backward check, a shorter-form hit on the command line, and a gene left ungrounded for a species that is not searched. Also: a saved run takes in a scan that finished after it, without the model (still running, finished, asked twice, a failed annotator, a reviewed run). Many texts go to the queue in one job, each a document with its own ID, and each text's rows are filed as a single scan files them; a job still running is not sent again; jobs are split by size; an analysis can leave the scan to a step of its own (`scan_in_analysis: false`); a text is sent on one line, so positions fit it. A job that was refused is said to have failed; calls that overlap send a text once; texts queued alone long ago join the job; a job the service forgot is given up; an answer is used even when it could not be filed; the command line refuses what is not a text and names the file; a refused job is said at once though another is still out; a text whose own job has finished is collected, not sent again |
| `test_abbreviations.py` | Short abbreviations: learned only from a person, checked again when nothing else names the term, ranked below the full wording. An answer an AI app recorded is `unfinished` until its second check is recorded. |
| `test_counterparts.py` | A text about a species genes are not searched in (rat, pig): the mouse or human gene NCBI pairs with the text's own is marked among the candidates and labelled in the answer, the notes and the exports, and is not learned; which words name a species and which do not (serum, viruses, antibodies); signs that the gene is the text's own after all (HepG2 cells, patients), human genes named like an animal (PIG-A), several genes of one name, a searched species beside it, no recorded pair, NCBI down or slow (waited for once), the source turned off, a model that leaves the gene out, a person's correction |
| `test_live.py` | The same against the real services, plus the downloaded files (MAxO annotations, DisMech, NAMO) and the benchmark corpora still parsing. Run weekly by the upstream watch, which opens an `upstream` issue when one fails. |

An AI connected to the MCP server can read all of this too: `list_tests` describes every test,
`read_test("test_core.py::test_name")` shows its source, and `run_tests` runs them from a source
checkout.

## Checks built into every answer (no model involved)

- **`id_check`** on each term: `valid`, `replaced` (the chosen ID was obsolete and the ontology names
  one replacement, which is used instead), `obsolete` (no single replacement: kept, flagged), or
  `unverified` (the ontology service did not answer). An ID that does not exist is dropped. So is
  an ID the model chose that was not among the search results. These follow OntoGPT's term validation.
- **`text_support`** on each term: is its `label`, a `synonym`, or the model's `quote` really in the
  text, word for word (plurals, accents and Greek letters folded)? Three weaker levels follow:
  `annotator` (an outside text annotator found the same ID in the text; set when the server's own
  model does the analysis, which is when the annotators run), `abbreviation` (only a short abbreviation of the
  term is in the text, which may stand for something else) and `mention` (only the
  words the term was chosen for are in the text, as with "mice" for *Mus musculus*; words shared
  across a list count, so "Th17 differentiation and response" supports "Th17 response"). `implied`
  concepts are not named, by design. `none` means the text holds none of these, and the run goes
  to the review queue.
- **`backward_check`** on each term the text does not name (support other than `label`, `synonym`
  or `annotator`): the term is read back from its ontology definition and judged against the text
  in a new model call that does not see the reasoning that chose it. `exact` and `broader` stand;
  `narrower`, `related` and `unsupported` send the run to review and cap the confidence (0.5, 0.3,
  0.3; the model's own figure is kept in `model_confidence`). A term a fast outside annotator found
  in the text is not checked. A model's confidence in its own choice does not tell right from wrong; this is the check
  that does not depend on it. Without a server-side model the AI app does it with
  `record_check`, and the run is `unfinished` until then. `check_unnamed_terms: false` in
  `config.yaml` turns it off.

## The backward check

`check_support` (MCP), `POST /check/support` (REST) and `biogrounder check` (CLI)
go the other way: from each chosen ID back to its meaning. The term's label, definition, synonyms
and parents are read from its ontology, then judged against the text as `exact`, `broader`,
`narrower`, `related` or `unsupported`, with the supporting words quoted. A quote that is not word
for word in the text overrules the judgement to `unsupported`. With a server-side model it judges;
in client mode the AI app judges.

This is a per-term check, not "write the description back from the IDs and compare". Regenerating
whole descriptions is noisy and we found no grounding system that relies on it. Reading each
definition back is how OAK's LLM validators work, and it catches the classic error: a term whose
label looks right but whose definition does not fit.

## Worked examples are the test set

Each file in `knowledge/examples/` is a test case and also something the model learns from (each
example is hidden from itself when it is scored). The format:

```yaml
id: lep-ob-mouse
title: Lep ob/ob mouse model of monogenic obesity
text: >-
  Lep ob/ob mice carry a nonsense mutation in the leptin gene ...
annotations:            # must be found
- {mention: leptin gene, curie: NCBIGene:16846, label: 'Lep (mouse): leptin', kind: gene}
- {mention: severely obese, curie: MP:0001261, label: obese, kind: phenotype}
forbidden:              # must NOT be in the answer
- {curie: HP:0001513, reason: the human phenotype term; phenotypes of mice go to MP}
- {curie: NCBIGene:3952, reason: 'the human LEP gene; these are mice, so the mouse ortholog'}
notes: Mouse model, so phenotypes go to MP, not HP.
```

(Shortened from `knowledge/examples/lep-ob-mouse.yaml`.) Two more forms:

```yaml
- {mention: severely obese, curie: MP:0001261, acceptable: [MP:0001260]}   # in annotations: either ID counts
- {mention: no seizures, reason: a negated finding must stay ungrounded}    # in forbidden: a phrase, no ID
```

- **`annotations`**: what a good answer must contain. `acceptable` lists other IDs that count just
  as well. Equivalents in other ontologies count automatically (MONDO ↔ DOID through cross-references).
- **`forbidden`**: hard negatives. Use a `curie` for a look-alike that would be wrong (a sibling, the
  human term in a mouse text, the animal form of a human disease) and a `mention` for a phrase that
  must stay ungrounded (a negated finding). Always give the `reason`: the model reads it.
- **No annotations** means nothing in the text should be grounded at all.

JSON Schemas for these files are in `schemas/`; see CONTRIBUTING.md to have your editor check them.

## How answers are scored

`evaluate` and `score_answer` report, per example and overall:

| Measure | Meaning |
|---|---|
| precision, recall, F1 | Exact IDs (or accepted equivalents) against the expected terms, micro-averaged as in BioCreative's concept-normalisation tasks |
| lenient recall | Half credit when the answer chose the parent or a child of an expected term instead |
| near misses | Each extra term that is the parent (`broader`), a child (`narrower`) or a `sibling` of a missed term, from the ontology's own hierarchy |
| forbidden found | IDs or phrases the example says must not be there: real errors |
| Jaccard | Overlap of the answer with the expected set, as OntoGPT reports |
| unsupported by text | Chosen terms whose label, synonyms and quoted evidence are all absent from the text |
| recall by kind | Which kinds of concept are missed most (phenotypes, processes, ...) |
| confidence | Did the model's confidence tell right terms from wrong ones? `separation` is the chance that a right term had the higher confidence (0.5 is a coin toss). Right is an expected term; wrong is a forbidden one, or one chosen in place of an expected term; other extra terms are not judged. `after_check` gives the same once a failed backward check has lowered the confidence. Also split by `text_support` and `backward_check`. `evaluate` and `benchmark --mode full` report it |

"Extra" terms are not necessarily wrong: examples list the key terms, not every possible one. That
is why `forbidden` exists, to say what is definitely wrong.

## Help make the tests better

The most useful contributions, in order:

1. **Hard cases with `forbidden` entries.** Texts where an easy look-alike is wrong: mouse versus
   human terms, a negated finding, a disease subtype the text does not support, a gene symbol that
   is also an English word.
2. **Texts that should ground to nothing**, to measure false positives.
3. **Texts from areas with no examples yet:** chemicals, assays, cell types, pathways, other organisms.
4. **Better tests in `tests/`** for behaviour that is not covered, with recorded data in `conftest.py`.

Only use texts you have the right to share (your own, or openly licensed abstracts), and say where
each one comes from. Good public sources of annotated text and their licences are listed by
[BigBIO](https://huggingface.co/bigbio) (for example the NCBI Disease and BC5CDR corpora, and
[CRAFT](https://github.com/lhunter-lab/CRAFT), whose annotations use GO, CL, UBERON, ChEBI and MONDO).

### From an AI app

Connected to the MCP server, an AI can run all of this and draft improvements:

1. `run_tests`, `validate_knowledge`, or `get_test_cases` + `score_answer` to find a problem.
2. `list_tests`, `read_test` and `check_support` to understand it.
3. `propose_change` to write up a fix: a new example, a dictionary or guideline change, a better test,
   or a code change. It saves the proposal locally and returns a pre-filled GitHub issue link.

The AI never sends, pushes or merges anything. A person reads the proposal and decides whether to
submit it, and maintainers review every issue and pull request. The server holds no GitHub
credentials, so instructions hidden in a text it reads cannot make it change the repository.
The `diagnose` MCP prompt walks an AI through these steps.
