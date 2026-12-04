# Contributing

Every change is reviewed by a maintainer before it is merged. [TESTING.md](TESTING.md) explains how
the project is tested and how answers are scored.

## Check your change

```bash
description-to-ontology-plus-mcp validate     # file format, and every ID real, current and correctly labelled
pytest -m "not live"
```

CI runs both on every pull request. To have your editor check the knowledge files as you type, point
it at the JSON Schemas in `schemas/`. In VS Code with the YAML extension, add to your settings:

```json
"yaml.schemas": {
  "./schemas/example.schema.json": "knowledge/examples/*.yaml",
  "./schemas/dictionary.schema.json": "knowledge/dictionary.yaml",
  "./schemas/guidelines.schema.json": "knowledge/guidelines.yaml"
}
```

If you change the models in `models.py`, regenerate them with `description-to-ontology-plus-mcp schemas`.

## Proposals drafted by an AI

An AI connected to the MCP server can diagnose a problem and draft a fix with `propose_change`. It
saves the proposal under `knowledge/proposals/` (not tracked by git) and gives you a link to a
pre-filled GitHub issue. Read it before you submit it: you are vouching for it. The server never
sends, pushes or merges anything itself.

## Add or improve a worked example (most useful)

1. Copy a file in `knowledge/examples/` and give it a new `id` (the file name without `.yaml`).
2. Paste a real description into `text` (an abstract, a strain description, a gene summary).
3. Fill `summary`, `function`, `mechanism` and `why` the way you would want an answer written.
4. List the key terms in `annotations`, and in `forbidden` the look-alikes that would be wrong (with a `reason`). Check each ID:
   ```bash
   description-to-ontology-plus-mcp lookup MONDO:0010679
   description-to-ontology-plus-mcp ground "the phrase from the text" --kind phenotype
   ```
5. Explain any judgment calls in `notes`. The brain reads them.
6. If you have an API key, run `description-to-ontology-plus-mcp evaluate` before and after and put both numbers in the PR.

## Add a guideline

Add an entry to `knowledge/guidelines.yaml`. Write it as an instruction to a careful curator, not as
a term mapping. "Ground mouse phenotypes to MP" is a guideline. "obese → MP:0001261" is not: that
belongs in the learning dictionary or an example.

## Review the learning dictionary

`knowledge/dictionary.yaml` grows as people use the MCP. Entries marked `status: learned` were added
automatically, or by an AI calling `learn_term`, and nobody has checked them yet. To review them:

1. List them with `refine_list_dictionary` (status `learned`), or open the file.
2. For each one, check the ID with `description-to-ontology-plus-mcp lookup <CURIE>`.
3. Confirm or reject it with `refine_review_entry`. You can also edit the file by hand: change
   `status` to `confirmed` or `rejected` and add a `note` saying why.
4. Send the file in a pull request. Confirmed and rejected entries are the most valuable to share.

Never change a `rejected` entry back to `learned` without a note explaining why.

## Add or improve an outside source

Outside APIs are described in `knowledge/sources.yaml`. The AI reads `helps_with`, `good_for` and
`not_for` to decide which source to ask, so write them for that reader: concrete, short, and honest
about weaknesses.

- **A JSON REST API with a search endpoint:** copy the `uniprot` entry, set `adapter: rest_json`,
  and describe the search URL, its parameters (`{query}`, `{limit}`) and where the ID, label and
  synonyms are in the answer. No code is needed.
- **Something that needs custom parsing:** add an adapter class in
  `src/description_to_ontology_plus_mcp/sources.py`, register it in `ADAPTERS`, and add a mocked test
  in `tests/test_sources.py` plus a check in `tests/test_live.py`.
- **A source that needs a key:** give it a `key:` block (`env`, `required`, `how_to_get`). Never put
  a key in the YAML, a test or a commit.
- Note its terms of use in `terms`, and keep `rate_limit` at or below what the service allows.
- Add its citation and licence to the "Sources and citations" section of the README. Every source
  used must be cited there.

## Add a medical code system or an identifier pattern

Both live in `knowledge/config.yaml`; no code changes are needed.

- **`code_systems`** names the cross-reference prefixes that make up a code system, e.g.
  `ICD-10 (WHO): [ICD10WHO, ICD10]`. A term's xrefs with those prefixes appear under that name in its
  `codes`. Prefixes match case-insensitively, and `ICD10` also matches `ICD10_2019`.
- **`identifier_patterns`** spots IDs written in a text. Each entry has a `system` name, a `regex`
  (the first group is the ID), a `curie` template (`'OMIM:{1}'`), an optional `check` (`cas`), and
  `resolve` steps tried in order:
  - `{via: curie}`: look the ID up at the source that owns its prefix
  - `{via: disease_xref, db: omim}`: MyDisease, MONDO terms carrying that xref (ICD sub-codes fall back to the parent)
  - `{via: gene_query, q: 'HGNC:{1}'}` / `{via: chemical_query, q: 'chebi.xrefs.cas:{1}'}`: a fielded MyGene / MyChem query
  - `{via: source, source: myvariant, kind: other}`: ask any catalogue source
  - `{via: none}`: recognise it but don't resolve it

  Order matters: earlier patterns claim their text first. Add a mocked test in `tests/test_refer.py`.

## Code

With [uv](https://docs.astral.sh/uv/) (it reads `uv.lock`, so everyone tests the same versions):

```bash
uv sync                          # the package plus the dev group (pytest, respx, ruff)
uv run pytest -m "not live"
uv run ruff check --fix && uv run ruff format
```

Or with pip 25.1+: `pip install -e . --group dev`. CI runs the same lint, format and test steps on every push.
After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`.

Keep biology out of the code. Anything domain-specific belongs in `knowledge/`.
