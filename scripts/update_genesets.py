"""Rebuild src/biogrounder/data/genesets.tsv from the Monarch Initiative's genesets repository.

    python scripts/update_genesets.py                 # the newest commit of its main branch
    python scripts/update_genesets.py --commit SHA    # a given one

genesets keeps one YAML file per curated gene set (https://github.com/monarch-initiative/genesets, curation/genesets):
where its genes come from or what was done to the cells (`contexts`), and which GO terms its curators judged core to
it. This makes one table of them: a disease, cell type, phenotype or chemical, and the core GO terms of its gene sets,
with the PubMed IDs given as support. It does not copy their descriptions, their notes, or the sentences they quote
from papers, which are the papers' own. Nothing is added, and no term is mapped to another.
"""

from __future__ import annotations

import argparse
import io
import re
import tarfile
from pathlib import Path

import httpx
import yaml

REPO = "https://api.github.com/repos/monarch-initiative/genesets"
OUT = Path(__file__).resolve().parents[1] / "src" / "biogrounder" / "data" / "genesets.tsv"
FILE = re.compile(r"^[^/]+/curation/genesets/[^/]+\.yaml$")
CONTEXTS = {"cell_type", "disease", "infection", "phenotype", "chemical_perturbagen"}
PREFIXES = {"CL", "MONDO", "HP", "CHEBI"}
CORE = {"core_process", "core_component"}
COLUMNS = ["context_id", "context_label", "go_id", "go_label", "aspect", "confidence", "gene_sets", "pmids"]
CONFIDENCE = ["high", "medium", "low"]


def rows_of(gene_sets: list[dict]) -> list[list[str]]:
    """One row for each context and GO term, with every gene set that links the two."""
    found: dict[tuple[str, str], dict] = {}
    for s in gene_sets:
        contexts = [c for c in s.get("contexts") or [] if c.get("context_type") in CONTEXTS and c.get("term")]
        for c in {c["term"]["id"]: c["term"] for c in contexts}.values():
            if c["id"].split(":")[0] not in PREFIXES:
                continue
            for a in s.get("associations") or []:
                if a.get("category") not in CORE or not str(a["term"]["id"]).startswith("GO:"):
                    continue
                new = {"context": c, "go": a["term"], "aspect": a.get("aspect"), "conf": set(), "sets": {}, "pmids": {}}
                row = found.setdefault((c["id"], a["term"]["id"]), new)
                row["conf"].add(a.get("confidence"))
                row["sets"][s["gene_set_id"]] = None
                for e in a.get("evidence") or []:
                    if e.get("supports") == "SUPPORT" and str(e.get("reference")).startswith("PMID:"):
                        row["pmids"][e["reference"]] = None
    out = []
    for (context, go), r in sorted(found.items()):
        best = next((x for x in CONFIDENCE if x in r["conf"]), "")
        sets, pmids = "|".join(sorted(r["sets"])), "|".join(sorted(r["pmids"]))
        out.append([context, r["context"].get("label") or "", go, r["go"].get("label") or "", r["aspect"] or "", best])
        out[-1] += [sets, pmids]
    return [[re.sub(r"\s+", " ", str(x)).strip() for x in r] for r in out]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--commit", default="main")
    args = parser.parse_args()
    with httpx.Client(timeout=120, follow_redirects=True, headers={"User-Agent": "biogrounder"}) as client:
        head = client.get(f"{REPO}/commits/{args.commit}").raise_for_status().json()
        commit, date = head["sha"], head["commit"]["committer"]["date"][:10]
        archive = client.get(f"{REPO}/tarball/{commit}").raise_for_status().content
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:  # read in memory, never unpacked
        texts = [f.read() for m in tar if FILE.match(m.name) and (f := tar.extractfile(m))]
    gene_sets = [d for d in (yaml.load(t, Loader=loader) for t in texts) if isinstance(d, dict) and "gene_set_id" in d]
    rows = rows_of(gene_sets)
    if len(rows) < 500:
        raise SystemExit(f"only {len(rows)} rows from {len(gene_sets)} gene sets: has their format changed?")
    about = f"# genesets, Monarch Initiative (MIT): commit {commit}, {date}, {len(gene_sets)} gene sets. See genesets.LICENSE"
    lines = [about, "\t".join(COLUMNS), *("\t".join(r) for r in rows)]
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{OUT.name}: {len(rows)} rows for {len({r[0] for r in rows})} terms, from {len(gene_sets)} gene sets")


if __name__ == "__main__":
    main()
