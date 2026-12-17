# Methods: how BioGrounder works, and why

For readers who want to judge, cite or change the method. To use BioGrounder, start with the
[README](../README.md). Every tool, field and setting is in [REFERENCE.md](REFERENCE.md).

- [Principles](#principles)
- [The steps of an analysis](#the-steps-of-an-analysis)
- [Finding the right term](#finding-the-right-term)
- [How a gene is found by its name](#how-a-gene-is-found-by-its-name)
- [Where the material comes from](#where-the-material-comes-from)
- [Genes of species that are not searched](#genes-of-species-that-are-not-searched)
- [Confidence, checks and review](#confidence-checks-and-review)
- [Literature connections](#literature-connections)
- [Looking into one run](#looking-into-one-run)
- [Asking again what did not answer](#asking-again-what-did-not-answer)
- [The outside text scan](#the-outside-text-scan)
- [Learning](#learning)
- [Knowledge folders and new releases](#knowledge-folders-and-new-releases)
- [Benchmarks](#benchmarks)
- [Related tools](#related-tools)

## Principles

1. **A model never supplies an ID.** Language models invent plausible ones. The model reads the text and
   chooses; the IDs come from live searches and are checked at their source.
2. **No biology in the code.** Terms come live from the ontologies, so a new ontology release is picked
   up by itself. What the service knows how to do (examples, rules, settings, sources) is in plain files
   in [`knowledge/`](../knowledge/) that anyone can read and correct.
3. **A failure is said, not hidden.** A service that did not answer should never look like "no such term"
   or "no connection". A failed main search or ID check sends the run to review, because the IDs may be wrong.
   A failed extra (a helper source, codes and links from Monarch, literature connections) is said in the run's
   `notes` and does not: the IDs are as good as they were, and only something around them is missing. Each
   failure is also listed in `failed_lookups`, so it can be [asked again](#asking-again-what-did-not-answer).
4. **A person's verdict wins.** Nothing learned automatically overrides a confirmed or rejected entry.
5. **Evidence is shown.** Each term says whether the text names it, how it matched and why it was chosen,
   so a reader can disagree.

## The steps of an analysis

```mermaid
flowchart TD
    T([Text]) --> S[0 · Spot IDs already in the text]
    S --> R[1 · Read: meaning and concepts]
    R --> G[2 · Retrieve candidates from live sources]
    G --> C[3 · Choose one ID per concept]
    C --> V[4 · Verify IDs, add medical codes]
    V --> L[5 · Connect through the literature]
    L --> F[6 · Save, flag what needs review]
    F --> D[7 · Learn confident mappings]
    K[(Knowledge files)] -.-> R
    D -.-> K
```

0. **Spot IDs.** Identifiers already in the text (OMIM, ICD, rsID, CAS, …) are resolved. Fast outside
   annotators run, and the PubTator3 text scan starts in the background.
1. **Read** (the model). What the text is about, its function, mechanism and purpose, and the concepts it
   names or implies, with search queries for each. The most similar worked examples, the guidelines and
   matching dictionary entries are shown to it first.
2. **Retrieve.** A live search of EBI OLS (MyGene.info for genes), plus the outside helpers for that kind
   of concept. An ID several sources agree on ranks higher. Confirmed dictionary entries are boosted and
   rejected ones pushed down.
3. **Choose** (the model). One ID per concept, only from the retrieved candidates.
4. **Verify.** Every ID is checked again at its source. One that does not exist is dropped; an obsolete one
   is replaced by its successor, or flagged where there is no single one. Equivalents (MONDO ⇄ DOID) and
   medical codes are added.
5. **Connect.** PubTator3 reports how the concepts are related in PubMed.
6. **Save.** The run is saved with the model that answered and the time each step took. Doubtful answers
   go to a review queue.
7. **Learn.** Confident, exact, unflagged mappings go into the dictionary.

Reading and choosing are separate calls so that the choice is made among real candidates. They can be
done by a server-side model or by the AI app you already use (`client` mode). In client mode
`record_analysis` accepts any ID that exists at its source and drops the rest.

## Finding the right term

- **The full wording outranks an abbreviation.** Each concept is searched by the words of the text and by its expanded
  wording. "p38" is a listed synonym of POLDIP2, an unrelated gene, so for "p38" searched as "MAPK14" a term that only the
  abbreviation names is placed below those the wording names. When the wording names none, the abbreviation counts
  in full.
- **The text's own long form is searched too.** Where a text writes "rheumatoid arthritis (RA)" or "RA (rheumatoid
  arthritis)", a later "RA" is also searched as "rheumatoid arthritis", and "RA biosynthesis" as the phrase spelled
  out. The long form is the fewest words before the bracket whose first letters spell the abbreviation, or else the
  fewest that hold its letters in order (after Schwartz and Hearst, 2003). An abbreviation the text explains in two
  ways is left alone. The long form is searched after the wordings the concept came with and takes no search from
  them, so a misread one ("PD (previously described)") removes nothing, though a term it names can move above one
  that only the abbreviation names. Without it, "RA" alone is refractory anemia and "MS" is myeloid sarcoma.
- **A disease named after its gene is found through the gene.** "SLC6A1-related epilepsy" and "KCNQ2 encephalopathy"
  have no term of that name, and a search gives only "epilepsy". When no term is named by the whole phrase and a
  word of it is the official symbol of a human gene, Monarch is asked which diseases that gene causes. Those that
  are a kind of what the rest of the phrase names (they descend from "epilepsy") are offered above it, the ones that
  carry the gene's name and the most specific first, at most five, each marked `by_gene`. If the gene causes the
  very disease the phrase names and Monarch records no other gene for it ("HTT-related Huntington disease"), that
  one stays first, above its subtypes; a group many genes cause ("dilated cardiomyopathy") goes after the gene's
  own kind of it. When
  the rest names no kind ("LIG1 syndrome"), the gene's disease is offered only if it causes exactly one, and it goes
  first only if the search found it too: "CAD patients" means coronary artery disease, and CAD is also a gene. Nothing is guessed from a
  list: the gene, its diseases and their parents all come from MyGene.info, Monarch and MONDO at that moment.
- **An animal's disease does not outrank the human one.** MONDO holds diseases of dogs, pigs, cats and macaques under
  "non-human animal disease", named like the human ones, and a search for "LMNA-related dilated cardiomyopathy"
  gives the dog's first. Each MONDO candidate is checked against that branch, and an animal's disease is placed
  below the human diseases the phrase names. In a text about that animal and not about people, it goes first. It
  stays where the search put it when the animal is only mentioned (a text about patients that names a dog, or the
  marker "DOG-1"), when a person confirmed it, and when no human disease is named by the whole phrase ("feline
  infectious peritonitis"). The animal is read from the end of the term's label and matched to the words of the
  text, so "canine" or a breed's name is not recognised as a dog unless the organism was grounded as one.
- **Describing words are dropped when they hide a term.** OLS needs every word of a query to match, so
  "primary rat hepatocytes" finds nothing. If no term is named by the whole phrase, its leading words are
  dropped ("hepatocytes"), and the match is marked as broader than the phrase, because it is. A negated
  phrase ("no seizures", "non-ciliated cells") is never shortened: that would reverse its meaning.
- **A cell line is a cell line.** "A549 cells" means that line, not "lung epithelial cell" or
  "adenocarcinoma". It is grounded to Cellosaurus, and its species, tissue and the donor's disease are
  given as its origin, not as findings of the text.
- **One ID is listed once.** When two phrases of a text get the same ID, the better supported one carries
  it and lists the other. Each phrase keeps how it was itself chosen, so learning, confirming or
  correcting one does not change the other.
- **Helpers stay in their field.** An outside source can only add IDs from ontologies allowed for that kind
  of concept, or IDs it is the authority for (Reactome pathways, say).
- **A MeSH code becomes a ChEBI ID only on good evidence.** MyChem.info files some compounds under a MeSH
  code by a loose name match, so "lipid kinase inhibitor" carries the code of Lipids. A match needs the
  same name, or a curated source with the same code in a record that is not filed under another substance.
  Otherwise the MeSH ID is shown, since no ChEBI ID is better than another compound's.

## How a gene is found by its name

Papers mostly name the protein and write it their own way: "IL-1β", "cPLA2α", "TARC/CCL17", "E-cadherin". Gene
databases list symbols and aliases, in other spellings. The ID given is the gene's; a protein is filed under the gene
that makes it, and its UniProt accession is listed with the gene.

- **The whole name has to match.** A gene counts as named when its symbol, its full name or another name on its record
  is the phrase, whatever the dashes, spaces and capitals, with Greek letters spelled out (β, beta) or as a Latin
  letter (TNFA). A symbol or full name outranks another name. Matches on some of the words are used only when no gene
  has the name.
- **A slash joins two names** ("TARC/CCL17") or two numbers ("ERK1/2"). They are looked up apart, and a gene that both
  name comes first. "C/EBPβ" and "C57BL/6" are left whole, and an ion is no gene ("Ca2+/CaMKII").
- **Among genes that share a name, the one more of whose names contain it comes first.** Six human genes have been called
  "p38"; for MAPK14 it is also "p38 MAP kinase" and "p38alpha". This is a guide and not a proof: "p38" is strictly a
  family of four genes, and the model still chooses.
- **UniProt fills the gaps.** Where the gene search has no match, or only in one species, reviewed UniProt proteins of
  that name are looked up, and the gene is offered. A protein made by several genes is left out, and so are the parts a
  protein is cut into. Listing the proteins themselves was tried and was worse: those of other species crowded the list.
- **The gene of the text's species comes first.** In a text about mice and no other searched species, Casp3 is put above
  CASP3. If the name is on record only for the other species, NCBI's ortholog pairs give the text's own gene. The
  species is read from the concepts, or else from words such as "mice" and "patients"; what antibodies are raised in or
  against does not count, nor does serum, except as a sample ("in mouse serum"). If both species are named the order is
  left alone, and if none is, the first of `gene_species` (human) wins, unless the phrase is written as the other's
  symbol is ("Hoxa1").
- **What stays hard:** family names (p38, JNK), an abbreviation the authors made up, and a name that two unrelated genes
  share.

## Where the material comes from

A method that "replaces the mouse test" and one that "uses mouse cells" both name mouse, and both get the term for
mouse. Only the second takes its material from mice. So the reading also says what the method's own cells, tissue or
other material come from (an organism, an animal the method uses, or a cell line), and copies the words that say so.
Which of the organisms and cell lines a text names are the method's own is a judgement of meaning, so it is the
model's; a cell line is never added because the text names it, since the method may be replacing it.

What can be checked is checked: the words must be in the text and name the organism or the cell line, or a note says
otherwise. The ID does not come from the model: a common word for a laboratory species means that species, a cell
line's species is the one its record gives, and another organism gets the run's own term for it or the ID a search
names exactly. In client mode that own term is the calling AI's choice, verified like every other ID.

The source also settles whose genes a text is about. A text that measures Bsep in pig hepatocytes and replaces a
rat test is about pig genes: the mouse gene shown is labelled the counterpart of the pig gene, not the rat one. When
the source is not given, every organism the text names counts, as before, since a text about genes may have no
method at all.

## Genes of species that are not searched

Genes are searched in human and mouse by default (`gene_species`). For a text about rats, "Bsep" finds the
human and mouse genes, and a model may rightly hesitate to give either, since neither is a rat gene.

So when a text is only about animals that are not searched, the candidates that NCBI's ortholog data
pairs with a gene of that animal are marked as counterparts, and the model is told that the species alone
is no reason to decline. The chosen gene carries `counterpart_of` with the animal and its own gene: mouse
Abcb11, the counterpart of rat Abcb11. The answer stays a gene that was searched for, labelled as what it
is. The rat gene has a counterpart in each species searched, human and mouse alike, and which of them a model
picks means nothing; so the others are named too (`other_counterparts`), and someone who wants the mouse gene
finds it there.

What limits the label, and why:

- **The species is read from organisms, cell types, tissues, genotypes and gene phrases** ("rat
  hepatocytes"), for common laboratory and farm animals. Antibodies, serum and viruses do not count: a
  "rabbit anti-Bsep antibody" does not make a text about rabbits.
- **A sign of human or mouse rules that species' genes out as counterparts.** With "patients" or HepG2
  cells in the text, the human gene may be the text's own.
- **The organism must be part of the answer.** In `client` mode your AI must include it (or "rat hepatocytes") in
  `record_analysis`, not only in `ground_terms`, or the gene is not labelled.
- **The phrase is not learned** for the counterpart, since it means the other gene.
- **NCBI's data has gaps.** It pairs vertebrate genes, not those of flies or worms with ours, and lacks
  some pairs (none for human IL1B in the pig). The label is then missing, and a note says why.
- **A gene known by that name only in the text's own species is not found.** To search a species' own
  genes, add it to `gene_species`.

## Confidence, checks and review

**Confidence alone is not enough.** In a trial of 20 method descriptions with an open model, wrong and
right IDs had about the same confidence. So an answer also rests on two signals that are not the model's
opinion of its own choice:

- **Text support.** Is the term's label, a synonym or the quoted evidence in the text, word for word? No
  model is involved, so it cannot be talked round. A short abbreviation alone is not enough: it is often a synonym of
  several terms. A gene's official symbol is, as that is its name.
- **The backward check.** A term the text does not name rests on judgement alone. It is read back from its
  ontology definition and judged again, in a new call that does not see the reasoning that chose it. A
  verdict of narrower, related or unsupported sends the run to review and caps the confidence. This second
  look is a model's judgement too: it catches many wrong terms, not all. It runs by itself when the server has
  a model. In `client` mode your AI does it, and the run is `unfinished` until it has
  ([how](REFERENCE.md#finishing-an-answer)). It was a suggestion in the run's notes before 0.3.12, and nothing showed
  when it was skipped. The AI judges its own choice here, so this is weaker than a separate call: the server
  checks that the words it quotes are in the text, and does not let a verdict be taken back.

- **Checks that need no model.** The ontologies themselves say more than whether an ID exists. GO marks some
  terms as too general to annotate with, and keeps processes, functions and cell locations in separate
  branches; HP keeps modes of inheritance and frequencies apart from phenotypes. A chosen term is checked against both. A GO
  term of another branch is usually the right term read as the wrong kind ("insulin binding" read as a
  process), so it is listed as what it is; a term no kind fits goes to review. When the calling AI gives a label
  with its ID, the two must agree: an ID mistyped into another real one is caught by its label, an idea taken
  from [linkml-term-validator](https://github.com/linkml/linkml-term-validator).

**Why per term?** Writing the whole text back from its IDs and comparing would mostly measure writing
style. Reading one definition against the text catches the classic error: a term whose label looks right
and whose definition does not fit.

**What goes to review.** An ID that is dropped, obsolete, below the confidence threshold, unsupported by
the text, failed by the backward check, marked not for annotation, outside its kind's branch, or given with a
label that is not its own; and an answer in which no term got an ID, because a model that
read nothing looks the same as a text with nothing in it. A single phrase left without an ID is only
noted: it is usually a correct decision, and flagging each one would bury the doubtful IDs.

**To see how far confidence can be trusted for your model,** read `confidence` in the output of `evaluate`
or `benchmark --mode full` ([how to read it](REFERENCE.md#reading-the-confidence-report)).

## Literature connections

Connections come from [PubTator3](https://www.ncbi.nlm.nih.gov/research/pubtator3/), whose relations were
mined from PubMed by machine. They show that papers discuss two things together, not that a relation is
true.

- **Matching.** Diseases and chemicals are matched by MeSH code, or else by name (which
  the answer says); genes by NCBI Gene ID or symbol. PubTator3 keys genes by symbol, so mouse *Lep* and human *LEP*
  share evidence.
- **Variants are matched by rs number only.** A name such as "F508del" exists in many genes, and
  PubTator3's first matches for it were in the wrong ones.
- **Direction.** PubTator3 lists a pair in a fixed order that does not say which acts on which. Only a
  chemical acting on a gene, variant or disease is marked `directed`.
- **The word can be wrong.** A drug that restores a mutant protein is often listed as *inhibit*
  (ivacaftor and F508del). The relation is shown as PubTator3 gives it.
- **A floor on evidence.** Relations in fewer than three papers are left out and counted, since many are
  mining noise. Example papers are for that relation, not for the pair in general.
- **What a variant is linked to is background.** `variant_links` also names diseases and drugs the text
  does not. They are kept apart from the text's own connections and out of the knowledge-graph export, so
  that they are not taken for findings of the text.
- **One hop at a time.** Chains (chemical → gene → disease) run through hubs such as TNF or
  "inflammation" and give spurious paths. Chain hops yourself, and check each one.

## Looking into one run

A wrong or empty answer can come from the search (the right term was never offered), from the model (it was offered
and not chosen) or from an outage. The saved run shows the result and not which of these it was, and asking again may
not give the same answer. A [record](REFERENCE.md#a-record-of-one-run) keeps the model's requests and replies and
every lookup as they happened. It is off by default, because it holds the whole text several times over.

## Asking again what did not answer

Most of what an outage leaves out can be asked for again without the model, because the model's part is done: it
chose the IDs, and an ID check, Monarch's codes and links, equivalent IDs, what an ID written in the text refers to,
the text annotators and the literature connections only look up what it chose. `retry` asks only those that failed,
and keeps everything else in the run as it was. An ID that could not be checked is checked as the model chose it,
with everything a term gets; it can still turn out obsolete or not found. The answers are taken into the run as it is
when they arrive, so a review or a correction made meanwhile is kept.

A failed search is different. The model chose from the candidates the search gave, so a candidate that was missing
was never offered to it. Searching again now would change nothing the model saw, so those failures say
`analyze again`. The same goes for the orthology lookup for counterpart genes, which labels the model's choice in
light of the candidates.

## The outside text scan

PubTator3 can also tag a text of your own. The scan is a second reader: it supports terms the model chose
and lists terms it missed (`possibly_missed`). Those send the run to review: a run marked `auto` was
taken to need no one, and a term an annotator found in the text that the answer lacks is most often a term left
out. A term the run has under another ID, an equivalent or a code, does not count as missed.

- **It is a queue.** A short text takes one to three minutes, and NCBI offers no quicker route. Its
  [downloads](https://ftp.ncbi.nlm.nih.gov/pub/lu/PubTator3/) hold annotations of published articles, not
  a way to annotate a new text. So an answer waits a limited time, then goes out and says the scan is
  missing; the scan can be taken in later without asking a model again.
- **A text is sent once.** Its job is remembered and asked for again before a new one is queued, and the
  result is kept. What is kept is the tagged words and their IDs under a hash of the text, not the text.
- **The wait is per job, not per text.** Twenty texts sent one by one wait twenty times; sent as one job
  they wait once. That is why a batch is best scanned first.
- **All concept types are asked for.** Asking for one type did not shorten the wait when tried: the time
  goes to the queue, not to the tagging.
- **The taggers vary.** It sometimes picks an unexpected species for a gene, and its disease and chemical
  taggers are not always running: on 2026-12-08 it returned genes and species only.

## Learning

The dictionary records "this phrase means this ID". It is a nudge to the ranking and a precedent shown to
the model, not a lookup table, because the same phrase can mean different things in different texts.

Only exact, named matches with high confidence that were not flagged for review are learned, and only when
the phrase differs from the term's label (otherwise there is nothing to learn). Every ID is verified first.
Learned entries grow stronger as they recur, and a curator can confirm or reject them. A rejection is never
overwritten by learning.

A short abbreviation is learned only from a person. After "AD" was learned once from a text on Alzheimer disease, it
ranked Alzheimer disease above atopic eczema in a search for "atopic dermatitis".

## Knowledge folders and new releases

Your knowledge folder is yours, but a release also adds things worth having. A guideline,
example or source the folder never had arrives. A setting you never changed follows the release. What you
changed or removed stays as you left it, and so does a guideline, example or source the folder already has:
a release that corrects one does not change your copy. Your home folder follows releases by itself. A folder you
keep elsewhere is not touched until you run `biogrounder update-knowledge` in it.

## Benchmarks

[`TESTING.md`](../TESTING.md) explains how answers are scored. Grounding is also measured on two public
corpora annotated by experts: BC5CDR (1,500 PubMed abstracts; chemicals and diseases, MeSH) and CRAFT (97
full-text articles; ChEBI, CL, GO, MONDO, NCBITaxon, UBERON).

On samples of 60 BC5CDR and 63 CRAFT phrases, accuracy at 1 is 0.58 and 0.54 (0.53 and 0.49 before the
first runs exposed three ranking problems). Each phrase is grounded on its own there, without a model or
its context, so abbreviations such as "SRC" are expected misses, and a right concept still counts as a miss
when no cross-reference links it to the curators' MeSH ID. The samples are small: use `--mentions` and
`--docs` for larger ones.

## Related tools

| Tool | What it does | What it doesn't do |
|---|---|---|
| [OLS](https://www.ebi.ac.uk/ols4), [ols-mcp-server](https://github.com/seandavi/ols-mcp-server), [OntoMCP](https://github.com/jeanlouishoneine-tech/OntoMCP), [mondo-link](https://github.com/berntpopp/mondo-link) | Look up a **term you already have** | Read a description and work out function, mechanism or implied concepts |
| [OntoGPT / SPIRES](https://github.com/monarch-initiative/ontogpt) | LLM extraction grounded to ontologies | Isn't an MCP server; doesn't learn from curator corrections |
| [CurateGPT](https://github.com/monarch-initiative/curategpt) | AI-assisted curation workbench | Isn't a "what does this refer to?" service |
| [PubTator3](https://www.ncbi.nlm.nih.gov/research/pubtator3/), [BioPortal Annotator](https://bioportal.bioontology.org/annotator) | Tag entities in text | Don't reason about meaning, implied concepts or medical codes |

The standards and prior work BioGrounder builds on are cited in [SOURCES.md](SOURCES.md).
