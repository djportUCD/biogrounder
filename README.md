# BioGrounder

<!-- mcp-name: io.github.djportUCD/biogrounder -->

**Ever read a description and wondered which disease, gene, function, tissue or medical code it
means?**

Give BioGrounder the text (an abstract, an assay protocol, a mouse model, a gene summary), or give it to
your AI, and ask *"What does this refer to?"* You get the answer grouped by
category, with every ID checked against its source:

| You read… | You get… |
|---|---|
| "boys lose muscle strength in early childhood" | **disease** MONDO:0010679 Duchenne muscular dystrophy · **phenotype** HP:0001324 Muscle weakness |
| "Nrf2", "IL-1β", "TARC/CCL17", "the leptin gene" | **gene, or the protein it makes** NCBIGene:4780 NFE2L2 (human), with HGNC, OMIM, Ensembl and UniProt IDs |
| "SLC6A1-related epilepsy"; "rheumatoid arthritis (RA) … in RA" | **a disease named after its gene** MONDO:0014633 epilepsy with myoclonic atonic seizures, one SLC6A1 causes · **an abbreviation the text spells out** MONDO:0008383 rheumatoid arthritis |
| "chloride transport across the apical membrane" | **function / process** and **cell location**: GO terms |
| "the Keap1-Nrf2-ARE pathway" | **pathway** Reactome:R-HSA-9755511 KEAP1-NFE2L2 pathway |
| "primary rat hepatocytes", "bovine cells" | **cell type** CL:0000182 hepatocyte · **organism** NCBITaxon:9913 *Bos taurus* |
| "HaCaT keratinocytes", "A549 cells" | **cell line** Cellosaurus:CVCL_0038 HaCaT · Cellosaurus:CVCL_0023 A-549, with its origin |
| "cinnamaldehyde", "CAS 60-18-4" | **chemical** CHEBI:16731 (E)-cinnamaldehyde · CHEBI:17895 L-tyrosine |
| "a cell viability assay", "genotoxicity testing" | **assay / method** BAO:0003009 · BAO:0002167 |
| "enzyme replacement therapy", "homozygous", "22q11.2" | **medical action** MAXO:0000933 · **genotype** GENO:0000136 · **chromosome region** CHR:9606-chr22q11.2 |
| "OMIM 219700", "ICD-10 E84.0", "rs113993960" | **IDs already in the text, resolved**: cystic fibrosis (MONDO:0009061); a variant in CFTR |

Diseases and genes come with their **medical codes** (OMIM, ICD-10, ICD-11, MeSH, UMLS, SNOMED CT,
Orphanet and more), and the findings with **how papers connect them**. A disease or a cell type also lists
**what its curated gene sets are known for** (hepatocyte: xenobiotic metabolism, gluconeogenesis, the urea cycle),
as background on the term.

- **It never makes up an ID.** Every ID is checked at its source. One that does not exist is dropped, and one that
  could not be checked is marked. A term too general to use, or of the wrong kind (a mode of inheritance taken
  for a symptom), is sent for review.
- **It explains, too:** what the thing does, how and why, and how the concepts relate.
- **It tells what a method uses from what it replaces:** which organism the cells, tissue or animals come from,
  quoting the words that say so, or "not stated".
- **It checks its own answers** and sends doubtful ones to a review queue. When a source does not answer, it says
  which, and `biogrounder retry` asks it again later without asking the model again.
- **It learns** from confident answers and from your corrections. A person's verdict always wins, and only a person
  can teach it what a short abbreviation means.
- **It runs where you work:** in Claude or any other AI app that takes MCP servers (MCP, the Model Context
  Protocol, is how AI apps connect to tools), as a REST API, or on the command line.

> **Licence:** free for **academic research and teaching only**. Commercial use needs separate
> permission. See [Licence](#licence).

## Quick start

You need Python 3.15 or newer, on Linux, macOS or Windows. With [uv](https://docs.astral.sh/uv/) there is
nothing to install first:

```bash
uvx biogrounder status
```

### Claude Desktop

Add this to `claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "biogrounder": {
      "command": "uvx",
      "args": ["biogrounder", "mcp"]
    }
  }
}
```

If Claude Desktop can't find `uvx`, give its full path (`which uvx`, or `where uvx` on Windows).

### Claude Code

As a plugin, which also teaches Claude which tool to use when:

```text
/plugin marketplace add djportUCD/biogrounder
/plugin install biogrounder@biogrounder
```

Or just the MCP server: `claude mcp add biogrounder -- uvx biogrounder mcp`

### Then ask

> What does this abstract refer to? …
>
> Which disease is "ORPHA:586", and what are its ICD-10 and MeSH codes?
>
> How are the genes and chemicals in that run connected in the literature?
>
> That run mapped "loss of speech" to Aphasia; the right term is HP:0002371. Record that feedback.
>
> Remember that in our assay descriptions "IVM" means in vitro maturation.

### Command line and REST

The commands in this guide start with `biogrounder`. Install it once to have that command, or put `uvx` in front
(`uvx biogrounder identify "…"`):

```bash
uv tool install biogrounder         # or: pip install biogrounder
```

```bash
biogrounder identify "OMIM 310200, ICD-10 G71.0, rs113993960"
biogrounder ground "Duchenne muscular dystrophy" --kind disease
biogrounder connect NCBIGene:1756 MONDO:0010679

biogrounder refer "…" --record       # also keep a record of every model call and lookup

biogrounder api --port 8000         # REST API; docs at http://localhost:8000/docs
```

## What an answer looks like

For *"Lep ob/ob mice make no functional leptin ... overeat, become severely obese ..."* (shortened):

```text
summary     A mouse strain lacking leptin that models monogenic obesity
function    Leptin reports fat stores to the brain and suppresses appetite
mechanism   Fat cells secrete leptin in proportion to fat mass
why         Matches food intake to energy stores
relations   Lep loss -causes-> polyphagia; polyphagia -leads to-> obesity
source      mouse  "Lep ob/ob mice"  NCBITaxon:10090

genes       "leptin gene"     NCBIGene:16846  Lep (mouse), MGI:104663
phenotypes  "overeat"         MP:0001433      polyphagia
            "severely obese"  MP:0001261      obese
diseases    (implied)         MONDO:0013991   obesity due to congenital leptin deficiency
functions   "satiety signal"  GO:0032099      negative regulation of appetite
literature  Lep -associate-> obesity (number of papers, example PMIDs)
```

The answer is saved as a **run** with a status: `auto` (nothing needs a look), `needs_review` (with the
reasons), `reviewed`, or `unfinished`: your AI app has not yet done its second check of the terms the text does not
name. If it stops there, ask it to finish the check.

## What you can ask

| You want to know | MCP tool | REST | CLI |
|---|---|---|---|
| **Everything this text refers to** (start here) | `what_does_this_refer_to` | `POST /refer` \* | `refer "…"` \* |
| What the **IDs already in the text** mean | `identify_ids` | `POST /identify` | `identify "…"` |
| The best ID for **one concept you already have** | `ground_terms` | `POST /ground` | `ground "…" --kind cell_type` |
| Details of **one ID** | `lookup_term` | `GET /terms/{curie}` | `lookup ID` |
| The **equivalent ID** in another ontology (MONDO ⇄ DOID, …) | `crosswalk_term` | `GET /crosswalk/{curie}` | – |
| How the findings are **connected in published papers** | `find_literature_connections` | `POST /connections` | `connect --run RUN` |
| **What one term leads to** in the literature (what treats this disease?) | `find_literature_neighbours` | `POST /connections/neighbours` | `neighbours ID --kind chemical` |
| Whether **an answer holds up** | `check_support`, `check_consistency` | `POST /check/support`, … | `check`, `consistency` |
| A run as a **knowledge graph, Phenopacket or OMOP rows** | `export_run_kgx`, … | `GET /runs/{id}/kgx`, … | `export RUN` |

\* From REST and the command line this needs [a model of the server's own](#which-model-does-the-reading). In an AI
app, your AI does the reading.

For scripts, [exit codes](https://github.com/djportUCD/biogrounder/blob/main/docs/REFERENCE.md#exit-codes) say
whether trying again can help.

[All tools and commands](https://github.com/djportUCD/biogrounder/blob/main/docs/REFERENCE.md#tools)

## Which model does the reading

A model reads the text and chooses among the IDs that the searches found. Set `BIOGROUNDER_BRAIN` to say
which one:

| You have | `BIOGROUNDER_BRAIN` | What happens |
|---|---|---|
| **A chat subscription** (Claude, ChatGPT, …) | `client` (the default) | The AI app you already use does the reading, through MCP. No key, no extra cost. |
| **An API key** | `anthropic`, `openai`, `gemini`, `mistral`, `groq`, `deepseek`, `xai`, `openrouter`, `together` | The server calls the model itself. One call does everything, also from REST and the command line. |
| **A model on your own computer** | `ollama`, `lmstudio`, `llamacpp`, `vllm` | The same, without a key. The model runs locally, but the text still goes to NCBI [unless you turn that off](#what-is-sent-where). |
| **Another OpenAI-compatible server** | `openai-compatible` | Give its address in `BIOGROUNDER_LLM_URL`. |

```bash
biogrounder keys set openai        # typed as hidden input, never into a chat
export BIOGROUNDER_BRAIN=openai    # PowerShell: $env:BIOGROUNDER_BRAIN = "openai"
biogrounder llm models             # what your account offers; put one in BIOGROUNDER_MODEL
biogrounder status                 # the model in use, or what is missing
```

For a model on your own computer, start its server and load a model first.

In Claude Desktop, put the same settings in the `biogrounder` entry, as
`"env": {"BIOGROUNDER_BRAIN": "ollama"}`. Small local models make more mistakes: `biogrounder evaluate` shows
how a model does on the worked examples.

## Literature connections

BioGrounder looks up how the genes, diseases, chemicals and variants (rs numbers) in a text are related in
PubMed, using [PubTator3](https://www.ncbi.nlm.nih.gov/research/pubtator3/):

```text
$ biogrounder connect NCBIGene:4780 MONDO:0006525 CHEBI:16731

subject                     relation            object                       papers
(E)-cinnamaldehyde          positive_correlate  NFE2L2                           34
(E)-cinnamaldehyde          cause               allergic contact dermatitis      12
(E)-cinnamaldehyde          associate           NFE2L2                            8
allergic contact dermatitis associate           NFE2L2                            5
```

These relations were **mined from papers by machine, not curated**: read the example papers before you rely
on one. For a variant you also get the diseases and drugs most papers link it to, as background.

PubTator3 also reads your text as a second opinion, which takes one to three minutes. If an answer went out
first, `biogrounder complete RUN_ID` adds the result. For many texts, run `biogrounder scan-many texts/*.txt`
before you analyze them, so they wait once and not one by one.

## Teaching it

- **Correct it.** Tell your AI what was wrong, or use `refine_feedback`. The right ID is checked, then
  remembered, and a wrong one is ranked down. If the right ID can't be found or checked, the run stays in the
  review queue and says so.
- **Confirm it.** `refine_confirm_run` marks a run as right, and its mappings as confirmed.
- **Work through the queue.** The `review_queue` prompt walks you through flagged runs and newly learned terms.

What it learns is in plain files in `~/.biogrounder/knowledge`, which is yours: a release adds to it and never
overwrites your changes. If you keep the folder elsewhere, run `biogrounder update-knowledge` after an upgrade.

## Outside sources

It searches live in the EMBL-EBI Ontology Lookup Service and MyGene.info, with help from MyDisease.info,
MyChem.info, MyVariant.info, the Monarch Initiative, Reactome, Cellosaurus, NCBI and others
([the full list](https://github.com/djportUCD/biogrounder/blob/main/docs/REFERENCE.md#outside-sources)). None
of these needs a key. BioPortal adds more than 1,000 ontologies and a fast text annotator with a free one:

```bash
biogrounder keys set bioportal     # asks with hidden input, and stores it in your system's credential store
```

**Never type a key into an AI chat.**

## What is sent where

- **The phrases found in a text** are sent to the search services above, whichever model you use.
- **The text itself** is sent to NCBI's PubTator3 for the text scan, and to BioPortal's annotator if you stored a
  key for it. To stop that, set `enabled: false` for `pubtator_text` (and `bioportal`) in
  `~/.biogrounder/knowledge/sources.yaml`.
- **A model provider** gets the text if you chose one that is not on your own computer.

Do not give it patient records or anything else that must stay private.

## Limitations

- **Not for clinical use.** Answers are machine-generated and can be wrong.
- **Confidence is the model's own estimate** and does not reliably tell right from wrong. Look at whether the
  text names the term (`text_support` in the full run, which `get_run` shows) and at the review reasons.
- **Genes are searched in human and mouse.** For a text about another animal you get the human or mouse
  counterpart, labelled as that (`counterpart_of`). To search other species, set `gene_species` in
  `config.yaml`.
- **A disease named after a gene can mean several diseases.** "GCK diabetes" gets up to five that the gene
  causes, each marked `by_gene`. Your text has to say which.
- **Medical codes are as complete as the sources' cross-references.** Phenotype terms often have none.
- **Some things have no ID,** such as commercial tissue models, or general concepts like "cardiac arrhythmia"
  as a disease.
- **It depends on public services.** When one does not answer, the rest still runs. The answer says what did not
  answer and what may be missing because of it.

## Documentation

| Document | For |
|---|---|
| [Reference](https://github.com/djportUCD/biogrounder/blob/main/docs/REFERENCE.md) | Every tool, command, field and setting; batches, exports, a shared server, the container |
| [Methods](https://github.com/djportUCD/biogrounder/blob/main/docs/METHODS.md) | How it works, and why it was built that way |
| [Changelog](https://github.com/djportUCD/biogrounder/blob/main/CHANGELOG.md) | What changed in each version |
| [Sources and citations](https://github.com/djportUCD/biogrounder/blob/main/docs/SOURCES.md) | What to cite, and the data licences |
| [Testing](https://github.com/djportUCD/biogrounder/blob/main/TESTING.md) | How it is tested and how answers are scored |
| [Contributing](https://github.com/djportUCD/biogrounder/blob/main/CONTRIBUTING.md) | How to help |

## Contributing

The quickest way to help is a worked example, a guideline or a correction. `biogrounder share` gathers what you
improved on your machine into one proposal, which you read and submit yourself. Questions and ideas are welcome
in [Discussions](https://github.com/djportUCD/biogrounder/discussions).

## Sources and citations

If you use BioGrounder in published work, please cite this repository **and the sources you relied on**: the
ontologies and databases are the work of others, and
[docs/SOURCES.md](https://github.com/djportUCD/biogrounder/blob/main/docs/SOURCES.md) lists how each asks to be
cited. Everything fetched stays under its source's licence. One table in the package, a copy of part of the
Monarch Initiative's genesets, is under that project's MIT licence. Some code systems (SNOMED CT, UMLS, MedDRA,
DrugBank, KEGG and some ICD uses) need their own licence, so check before you redistribute results.

## Acknowledgements

BioGrounder was built for, and its development supported by, the public work on new approach methodologies
(NAMs) at [NAM Testing at UC Davis](https://namtesting.org) and [findNAMs](https://findnams.org): grounding
what a NAM is about, the disease, gene, cells or tissue it models, so that people can find the methods that
fit the biology they study.

## Licence

**Academic Research and Education Use Licence 1.1**: see
[LICENSE](https://github.com/djportUCD/biogrounder/blob/main/LICENSE).

- ✅ Free for non-commercial **academic research, teaching and scholarly publication** by individuals and
  non-profit academic or research institutions.
- ✅ You may modify it and share it under the same licence; cite it and the sources you used.
- 🔁 **Share improvements back:** if you share a modified version, or let others use one over a network, offer
  your changes to the project too (a pull request, or an issue linking to them). Changes you only use yourself
  are welcome but not required.
- ✍️ Contributions come in under the same licence; sign your commits off (`git commit -s`).
- ❌ **No commercial use** (companies, paid services, contract research) without separate written permission
  from the copyright holders.
- No warranty. **Not for clinical decisions.**

This is not an OSI open-source licence, because it restricts the field of use.
