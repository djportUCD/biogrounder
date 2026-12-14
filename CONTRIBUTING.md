# Contributing

Every change is reviewed by a maintainer before it is merged. [TESTING.md](TESTING.md) explains how
the project is tested and how answers are scored.

## Ways to give back

- **Already using it?** Run `share_improvements` (or `biogrounder share`). It gathers what you taught it on
  your machine (confirmed or rejected dictionary entries, new worked examples, new guidelines) into one
  proposal with a pre-filled issue. Read it, then submit it.
- **Changed the code in a copy or fork?** Please open a pull request. The licence asks for this when you
  share a modified version (section 3e), and it is how your fix reaches everyone.
- **Not sure yet?** Start a thread in [Discussions](https://github.com/djportUCD/biogrounder/discussions).

## Sign your work

Contributions come in under the project licence (section 8 of [LICENSE](LICENSE)). Sign off each commit
to certify the [Developer Certificate of Origin](https://developercertificate.org), that you wrote it or
have the right to submit it:

```bash
git commit -s -m "Ground ob/ob to MP:0001261"   # adds "Signed-off-by: Your Name <you@example.org>"
git rebase --signoff main                       # signs off commits you already made on your branch
```

A check on every pull request looks for the line (automated bot commits are exempt).

## Check your change

```bash
biogrounder validate     # file format, and every ID real, current and correctly labelled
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

If you change the models in `models.py`, regenerate them with `biogrounder schemas`.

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
   biogrounder lookup MONDO:0010679
   biogrounder ground "the phrase from the text" --kind phenotype
   ```
5. Explain any judgment calls in `notes`. The brain reads them.
6. If you have an API key, run `biogrounder evaluate` before and after and put both numbers in the PR.

## Add a guideline

Add an entry to `knowledge/guidelines.yaml`. Write it as an instruction to a careful curator, not as
a term mapping. "Ground mouse phenotypes to MP" is a guideline. "obese → MP:0001261" is not: that
belongs in the learning dictionary or an example.

## Review the learning dictionary

`knowledge/dictionary.yaml` grows as people use the MCP. Entries marked `status: learned` were added
automatically, or by an AI calling `learn_term`, and nobody has checked them yet. To review them:

1. List them with `refine_list_dictionary` (status `learned`), or open the file.
2. For each one, check the ID with `biogrounder lookup <CURIE>`.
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
  `src/biogrounder/sources.py`, register it in `ADAPTERS`, and add a mocked test
  in `tests/test_sources.py` plus a check in `tests/test_live.py`.
- **A source that needs a key:** give it a `key:` block (`env`, `required`, `how_to_get`). Never put
  a key in the YAML, a test or a commit.
- Note its terms of use in `terms`, and keep `rate_limit` at or below what the service allows.
- Add its citation and licence to [docs/SOURCES.md](docs/SOURCES.md). Every source used must be cited there.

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

## Where to document it

| Document | What belongs there |
|---|---|
| `README.md` | What a new user needs: what it is, how to start, what an answer looks like, the main limits. Short, with no history and no inner workings |
| `docs/REFERENCE.md` | Every tool, command, field and setting, to look things up in |
| `docs/METHODS.md` | How it works and why it was built that way, as it is now |
| `CHANGELOG.md` | What changed, one line each, under "Unreleased" until the next release |
| `docs/SOURCES.md` | Citations and data licences |

The README is also the project page on PyPI, where relative links do not work: link to other files with their
full GitHub address.

## Keeping up with outside sources

BioGrounder depends on services, files and links it doesn't control. Downloaded files (MAxO
annotations, DisMech, NAMO) are refreshed daily, and the last good copy is kept if a download fails.
For the rest, the repository watches itself:

| What changes | How it is noticed | What happens |
|---|---|---|
| A Python package or GitHub Action has a new release | Dependabot, weekly | A pull request |
| A link moved, or the CRAFT corpus or uv image has a new release | Upstream watch, weekly ([`check_upstream.py`](scripts/check_upstream.py)) | A fix offered as a pull request |
| A link is gone, or a source changed its answers or file format | Upstream watch: the live tests and the link check | An issue labelled `upstream` naming the source or link |
| An ID in the knowledge files was retired or relabelled | Knowledge check, weekly | The check fails, naming the ID |

Nothing is merged automatically. To run the watch by hand:
`uv run python scripts/check_upstream.py` (add `--fix` to apply the fixes) and `uv run pytest -m live`.
The same watch lists public forks with changes that aren't in `main`, so the maintainers can invite their
authors to open a pull request.

## Releasing (maintainers)

A release publishes the package to [PyPI](https://pypi.org/project/biogrounder/) and the server to the
[MCP Registry](https://registry.modelcontextprotocol.io/), from `.github/workflows/release.yml`. No tokens
are stored: PyPI and the registry both trust this repository's GitHub Actions identity (OIDC).

1. Set the new version in `src/biogrounder/__init__.py`, `server.json` (both `version` fields) and
   `.claude-plugin/plugin.json`. The workflow refuses a tag that does not match all of them. In
   `CHANGELOG.md`, give what is under "Unreleased" the version and the date.
2. Merge to `main`, then tag and push: `git tag v0.3.0 && git push origin v0.3.0`.
3. The workflow runs the offline tests, builds the package, checks it installs and starts, publishes to
   PyPI, creates a GitHub release, and registers the version in the MCP Registry.

One-time setup, done once by the PyPI project owner: on pypi.org, add a trusted publisher (a "pending
publisher" before the first release) for project `biogrounder`, owner `djportUCD`, repository
`biogrounder`, workflow `release.yml`, environment `pypi`.
