# Changelog

What changed in each version, newest first. Runs and knowledge folders from earlier versions load in
every later one; a step you need to take yourself is under **Upgrading**. How things work, and why, is
in [docs/METHODS.md](docs/METHODS.md).

## 0.3.13 (2026-12-17)

Finding the right term when the text does not use the term's own name: genes by the names papers use, diseases named
after a gene, abbreviations the text spells out. And one new kind of background on a term.

### Genes and proteins found by the names papers use

- A gene is now found by the name of its protein, by older names and by other spellings: "IL-1β", "TNFα", "p65", "TARC/CCL17",
  "μ-opioid receptor". Before, many of these found nothing, or an unrelated gene first.
- New source `uniprot_names`, on by default: when the gene search has no clear match, reviewed UniProt proteins are
  searched by their whole name, and the gene that makes the protein is offered.
- The species the text is about comes first when the human and the mouse gene match equally well. When the text does
  not say, the first species in `gene_species` does. Reagents such as "anti-mouse IgG" do not count as a species. If
  the matching gene of that species could not be looked up, the result says so.
- Measured with no AI model, on 164 names: the right gene came first for 155 (was 66) and was offered for 162 (was
  117). 89 of them are protein names drawn from UniProt, which the new source searches, so that part favours it. On the
  other 75, taken from papers, it came first for 68 (was 25). The fixes were made while looking at these names, so
  expect somewhat less on new ones.
- Still missed: "α-SMA", and short forms that only one paper uses.

### Abbreviations the text spells out, diseases named after a gene, animal diseases

- When a text says what an abbreviation stands for ("rheumatoid arthritis (RA)", "RA (rheumatoid arthritis)"), the
  spelled-out wording is searched too, also inside a longer phrase ("RA biosynthesis"). Before, "RA" gave refractory
  anemia first and "MS" gave myeloid sarcoma. It is searched after the wordings the concept came with, so it takes no
  search from them. A misread long form removes no result, though it can change their order.
- A disease named after its gene ("SLC6A1-related epilepsy", "KCNQ2 encephalopathy") has no term of that name. The
  diseases Monarch records the gene as causing are now offered, those of the kind the phrase names first (the kinds
  of epilepsy, here), marked with the new field `by_gene`. The broader term ("epilepsy") is still offered below them,
  and a chosen one says in its `rationale` which gene it was found through.
- MONDO also lists the diseases of dogs, pigs, cats and other animals, named like the human ones ("dilated
  cardiomyopathy, LMNA-related, dog"). Such a term came first for many human diseases. It now goes below the human
  disease the phrase names. In a text about that animal and not about people it comes first; where the animal is
  only mentioned, it stays where the search put it. Which terms are animal diseases is read from MONDO.
- Measured with no AI model. On the 118 answers of the 16 working texts, the right term came first for 94 (was 91) and
  was offered for 105 (as before). On 45 gene-named diseases picked after the first build (a few were then looked at while fixing), an animal's disease
  came first for 7 before and for none now (in the first three: 12 before, 1 now), and for 29 the first term is now
  a disease the gene causes. 25 common disease names ("asthma", "glaucoma") gave the same results as before. The 45
  were not checked one by one against a key, so read this as what changed, not as a score.
- Known limits: a gene that causes many diseases of one kind gets up to five of them, in no proven order ("GCK
  diabetes" puts type 2 diabetes before MODY 2); an abbreviation that is also a gene symbol ("CAD patients") gets that
  gene's disease offered below what the search found; an animal is recognised in the text by the name MONDO uses
  ("dog"), not by "canine" or a breed; each such phrase costs a few more lookups the first time.

### What a disease's or a cell type's gene sets are known for

- New source `genesets`, on by default: for a grounded disease, cell type, phenotype or chemical, `related` now also
  lists the GO processes and cell parts that the curators of the Monarch Initiative's
  [genesets](https://github.com/monarch-initiative/genesets) judged core to its gene sets, with the gene sets and
  PubMed IDs behind each. About 360 terms are covered ("hepatocyte": xenobiotic metabolism, gluconeogenesis, urea
  cycle). They are background on the term, not findings of your text, and are never used to choose a term.
- The table is a copy of part of genesets (MIT) and comes with BioGrounder, so nothing is downloaded.
  `scripts/update_genesets.py` makes it again from their repository. Credits are in
  [docs/SOURCES.md](docs/SOURCES.md).

### Upgrading

- Nothing to do. The two new sources, `uniprot_names` and `genesets`, are added to a knowledge folder that follows
  releases the first time 0.3.13 runs. To turn one off, set `enabled: false` for it in `sources.yaml`.
- A candidate can have a new field, `by_gene`, and `related` a new kind of link (`source: genesets`): check any
  script that lists them.

## 0.3.12 (2026-12-17)

A read through the whole code, for errors and slow spots, and four fixes for short abbreviations and the second check.

### Abbreviations and the second check

- What a short abbreviation meant in one text carried over to the next: after "AD" was learned from a text on Alzheimer
  disease, that ranked above atopic eczema in a search for "atopic dermatitis". Short abbreviations are now learned
  only from a person, and so are phrases that add nothing to one ("AD patients"). Those learned before have no effect until a person confirms them, and are not shared.
- A term that only a short abbreviation names no longer counts as named in the text ("p38" is a synonym of
  POLDIP2, an unrelated gene). It gets the second check. New `text_support` value: `abbreviation`.
- A term the full wording names ranks above one that only the abbreviation names: "p38" searched as "MAPK14" gives
  MAPK14 first.
- In an AI app, the second check was a suggestion that could be skipped. The run is now `unfinished` until it is done:
  `record_analysis` gives the terms with their definitions (`to_check`), and the new tool `record_check`
  (`POST /runs/{id}/check`) takes the verdicts. Nothing is learned from a term before that.

### Fixed

- A corrected term kept the codes, links and checks of the ID it had before, in the run and in its exports. It
  now gets those of its new ID. A rejected ID takes its codes, links and literature connections with it.
- A correction that could not be made (an ID that does not exist, a source that is down) marked the run
  `reviewed` all the same. The run now stays in the review queue and says what was not done.
- Work done on one run at the same time could be lost: two corrections, or a correction made while its literature
  connections were looked up. So could dictionary entries, when two servers used one knowledge folder.
- When the service that turns MeSH IDs into MONDO IDs did not answer, PubTator's whole scan or search was lost.
  What was found is now kept, with its MeSH ID, the failure is still listed, and `retry` completes it.
- A confidence outside 0 to 1 is put right: 95 counts as 0.95, and what is no confidence as 0. Taken as given, 95
  passed every check for doubtful IDs.
- An OpenAI-compatible model server that is busy (429 or 503) is asked again, up to three times, instead of losing
  the analysis. So is MyGene on a 429.
- The KGX export left out a relation when another one between the same two terms had the same Biolink predicate.
- REST: editing a worked example deleted its `forbidden` list, and a new one could not have any. `/crosswalk`
  answers 503 when its source is down, and the MCP tool says so.
- `benchmark --mode normalize` counts a search or cross-reference lookup that got no answer in `lookup_errors`.
  It was counted as a wrong answer only.
- One proposal file that cannot be read no longer hides the others.

### Faster

- The learning dictionary is indexed by word. With 2,000 entries, finding those for a phrase takes 0.2 ms (it took
  9), and adding 2,000 at once takes 0.1 s (it took 4.6). The same entries are found.
- The same gene asked for several times at once is one request to MyGene, and answers are kept for 24 hours as for
  the other sources.

### Upgrading

- A run whose correction failed is now `needs_review`, where it was `reviewed`. Runs corrected before this keep
  the old ID's codes; analyze the text again to replace them.
- The knowledge folder gets an empty `.lock` file. It can be deleted when no server is running.
- A run can have a fourth status, `unfinished`, and `text_support` a new value, `abbreviation`: check any script that
  lists them. Runs saved before this keep their status. `check_unnamed_terms: false` turns the check off, as before.
- `learn_term` refuses short abbreviations. Teach them with `refine_feedback`.

## 0.3.11 (2026-12-16)

### Fixed

- A new or empty folder named by `BIOGROUNDER_KNOWLEDGE_DIR` had no outside sources at all, and silently:
  it was created, never given the release's files, and `update-knowledge` adds only guidelines and examples. It
  is now given them the first time it is used, as the home folder is. A file already in it is kept.
- The container check on GitHub asks a registry again when it refuses for a while, instead of failing.

## 0.3.10 (2026-12-16)

### Changed

- A source organism's quote may be several spans of the text joined by "…" ("cells … from bovine ovaries").
  Each must be in the text; spacing and punctuation do not count. When one is not, `spans_not_in_text` names
  it. A term's quoted evidence is read the same way.
- A run with `possibly_missed` terms goes to review: before, it could stay `auto` with a term the annotators
  found and the answer lacked. A term the run has under an equivalent ID or a code is no longer listed. `retry`
  settles this for the IDs the run has now, also in a run with nothing to redo (no lookup is asked), and
  `retry --all` takes in every saved `auto` run with possibly missed terms. `review_possibly_missed: false` in
  `config.yaml` lists them only.
- A gene given as the counterpart of the text's own gene names that gene's counterpart in every species genes
  are searched in (`other_counterparts`), not only the one a model happened to pick: the mouse gene for rat
  Bsep, beside the human one. A correction of the gene updates the list.
- The README and the package name the work BioGrounder was built for: NAM Testing at UC Davis
  (namtesting.org) and findNAMs (findnams.org).

### Upgrading

- `review_possibly_missed` reaches a knowledge folder you keep elsewhere when you run `biogrounder
  update-knowledge` in it. Saved runs with possibly missed terms go to review when retried or completed again.

## 0.3.9 (2026-12-15)

### Added

- Three more checks of a chosen ID. A term its ontology marks as not for annotation (GO's
  `gocheck_do_not_annotate`) goes to review. A term must come from its kind's branch: a GO function chosen for a
  process is listed as a function, and an HP term outside Phenotypic abnormality and Clinical modifier (a mode of
  inheritance) goes to review. In client mode,
  a `label` given with an ID must be that term's. Settings: `not_for_annotation` and `kind_branches` in
  `config.yaml`.

### Upgrading

- The two new settings reach a knowledge folder you keep elsewhere when you run `biogrounder update-knowledge` in
  it; until then the checks run with the release's values. Runs saved before have no `label_given`.

## 0.3.8 (2026-12-15)

### Added

- `failed_lookups` and `failed_sources` on a run: each outside lookup that got no answer, its source, what it was
  for, and whether a retry can redo it. A runner can count failures by source instead of reading notes.
- `biogrounder retry RUN_ID` (or `--all`, MCP `retry_failed_lookups`, `POST /runs/{id}/retry`): asks again only the
  lookups that got no answer, without the model.

### Changed

- The notes for an ID written in the text, a text annotator and a source organism that did not answer now name the
  source, in the same words as the other `lookup failed:` notes.

### Upgrading

- Runs saved before 0.3.8 have `failed_lookups: null`: their notes still say what failed, and `retry` says it cannot
  tell. Knowledge folders need nothing.

## 0.3.7 (2026-12-14)

### Added

- Documentation split up: the README is for getting started, with the details in
  [docs/REFERENCE.md](docs/REFERENCE.md), the methods and reasons in
  [docs/METHODS.md](docs/METHODS.md), the citations in [docs/SOURCES.md](docs/SOURCES.md) and the
  history here.
- The README says what is sent to outside services and how to stop it. It used to say that with a local
  model only lookups leave your computer; the text also goes to NCBI's text scan.
- `--record` (or `BIOGROUNDER_RECORD=1`) keeps a record of one run: every model call, outside lookup and wait.
- A run names what made it: `biogrounder_version` and `knowledge_fingerprint`. `status` shows the current ones.
- Exit codes tell bad input (2), a model failure (3), an outside source failure (4) and a set-up problem (5) apart.
- `incomplete` on a run: a main search or an ID check got no answer.
- `source_organisms`: which organisms the method's own cells, tissue or animals come from, with the words that say
  so, or `not stated`. "Replaces the mouse test" and "uses mouse cells" are no longer the same. A cell line the method
  uses gives its species from Cellosaurus. `record_analysis` and `POST /runs` take it from the calling AI.

### Changed

- Where the source is given, only it decides whose genes a text is about: an animal the method replaces or is
  compared with no longer makes genes counterparts of that animal's.
- The command line exits with 2 to 5 where it used to exit with 1. `analyze` and `refer` exit with 4 when the
  answer they printed is incomplete; they used to exit with 0.

### Fixed

- MyGene.info being down no longer looks like "no such gene": the run goes to review.
- An error page sent in place of an answer counts as a failure of that source.
- Claude without a key gives a message, not a traceback.
- An analysis says in `notes` when an extra could not be looked up: literature connections, helper sources,
  Monarch's codes and links, curated treatments, equivalent IDs. It used to look as if there were none.
- `find_literature_connections` and `find_literature_neighbours` say when an ID could not be looked up, instead of
  calling it a kind PubTator3 does not have, and when example papers could not be fetched.

### Upgrading

- A script that reads exit codes: failures now exit with 2 to 5 instead of 1, and `analyze` and `refer` exit with
  4 when the answer is incomplete. See [exit codes](docs/REFERENCE.md#exit-codes).
- An AI app that records its own analyses can pass `source_organisms` to `record_analysis`. With the Claude Code
  plugin, update the plugin for the new guidance. Runs saved before 0.3.7 say `not judged`.

## 0.3.6 (2026-12-14)

### Fixed

- An answer in which no term got an ID goes to the review queue with a reason. It used to be saved as
  `auto`, with no warning.
- A correction for a phrase the run does not have adds the term to the run. It used to reach only the
  dictionary, and the run was marked reviewed while still empty.
- A correction that fails leaves a run without IDs in the queue.
- `check_support` on a run without terms says there is nothing to read back, and asks no model.

### Upgrading

- Empty runs saved as `auto` before are not changed by themselves. `biogrounder complete RUN_ID` flags
  one when it takes in the text scan.

## 0.3.5 (2026-12-14)

### Added

- Variants written as rs numbers take part in literature connections.
- `variant_links`: the diseases and chemicals most papers link each variant to, marked as background.
  Settings: `max_variants` and `links_per_variant`.
- `find_literature_neighbours` takes a variant, such as `dbSNP:rs334`.

### Fixed

- Some linked chemicals got another compound's ChEBI ID (Lipids became "lipid kinase inhibitor",
  Cisplatin became transplatin).
- A term PubTator3 did not answer for is named in `warnings` instead of being listed as `not_mapped`.

## 0.3.4 (2026-12-14)

### Added

- `counterpart_of`: when a text is about an animal whose genes are not searched (rat, pig, dog, ...), the
  human or mouse gene is labelled as the counterpart of the animal's own. New source: `ncbi_orthologs`.

### Changed

- A phrase that means another species' gene is no longer learned for the human or mouse one.

### Upgrading

- A knowledge folder you set with `BIOGROUNDER_KNOWLEDGE_DIR` needs `biogrounder update-knowledge` once,
  or no counterparts are labelled.

## 0.3.3 (2026-12-08)

### Added

- `scan-many`: many texts in one job for the outside text scan.
- `complete`: take a finished text scan into a saved run, without asking a model.
- `literature.scan_in_analysis: false`, for running the scan as a step of its own.
- `BIOGROUNDER_LLM_TIMEOUT` and `check_timeout_seconds`, for slow models.
- A cell line's `derived from` site carries its type, such as a metastatic site.
- `biogrounder ground` prints how each candidate matched.

### Fixed

- A slow model is reported as slow, and no longer fails the whole answer.
- A phrase said across a list counts as said ("Th17 differentiation and response" supports "Th17
  response").
- Positions returned by the text scan fit texts that have line ends.
- An ID a person rejected for a phrase is not offered again as possibly missed.

## 0.3.2 (2026-12-08)

### Added

- `other_mention_choices`: a saved run keeps how each phrase that shares an ID was itself chosen.

### Fixed

- A phrase that a correction splits off shows its own values, not those of the phrase it was listed
  under.

## 0.3.1 (2026-12-08)

### Added

- `backward_check`: a term the text does not name is read back from its definition and judged a second
  time. Turn it off with `check_unnamed_terms: false`.
- A confidence report in `evaluate` and `benchmark --mode full`.
- A knowledge folder takes in what a newer release adds, without losing its owner's changes
  (`biogrounder update-knowledge` for a folder outside the home directory).

### Changed

- A text is sent to PubTator3's queue once, a late job is collected, and results are kept for 7 days.
- Each phrase that shares an ID is learned, confirmed and corrected on its own.

### Fixed

- A server that refuses one request in every output form is no longer left in a simpler form for later
  requests.

## 0.3.0 (2026-12-08)

### Added

- Cell lines are a kind of their own (`cell_line`), grounded to Cellosaurus and then CLO.
- `share_improvements` (`biogrounder share`): one proposal from what you improved locally.
- `BIOGROUNDER_LLM_EXTRA_BODY`, for model-specific request fields.
- Two levels of text support, `annotator` and `mention`.
- A run records the model that answered, its output mode and the time each step took.
- Six guidelines and one worked example.

### Changed

- When a whole phrase names no term, its leading words are dropped ("primary rat hepatocytes" →
  "hepatocytes").
- Two phrases with the same ID give one annotation, with the other phrase in `other_mentions`.
- A phrase left without an ID is a note, not a reason for review (`review_ungrounded: true` restores
  that).
- An answer waits a limited time for the text scan (`literature.scan_wait_seconds`).
- Licence 1.1 adds a share-back condition for modified versions that are shared or used over a network.

## 0.2.0 (2026-12-04)

First public release.
