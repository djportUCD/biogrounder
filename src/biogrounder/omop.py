"""Export a run's terms for an OMOP CDM, as rows of the CDM's SOURCE_TO_CONCEPT_MAP table.

OMOP stores conditions, procedures and observations as concept IDs from the OHDSI Standardized
Vocabularies. Those vocabularies are licensed per user and downloaded from Athena (https://athena.ohdsi.org),
so they are not built in. Each grounded term becomes one row per code it carries that OMOP knows (SNOMED,
ICD10CM, MeSH, HPO, Mondo, ORPHAcode, ...), with `target_concept_id` 0 ("not mapped yet").

Give your own Athena download (the folder with CONCEPT.csv and CONCEPT_RELATIONSHIP.csv) and the
concept IDs are filled in locally: the code's own concept, then its standard concept through "Maps to",
the same route monarch-initiative/mondo2omop takes.
"""

from __future__ import annotations

import csv
import io
import sys
from pathlib import Path
from typing import Any

from .models import AnalysisResult

# Our code-system names (knowledge/config.yaml code_systems) -> OMOP vocabulary_id.
VOCABULARY = {
    "SNOMED CT": "SNOMED",
    "ICD-10-CM": "ICD10CM",
    "ICD-10 (WHO)": "ICD10",
    "ICD-9": "ICD9CM",
    "MeSH": "MeSH",
    "Human Phenotype Ontology": "HPO",
    "MONDO": "Mondo",
    "Orphanet": "ORPHAcode",
    "OMIM": "OMIM",
    "NCI Thesaurus": "NCIt",
    "MedDRA": "MedDRA",
}
# The term's own ID, when its ontology is an OMOP vocabulary.
OWN_PREFIX = {
    "HP": "HPO",
    "MONDO": "Mondo",
    "MESH": "MeSH",
    "ORPHA": "ORPHAcode",
    "ORPHANET": "ORPHAcode",
    "OMIM": "OMIM",
}
# Where each kind of term usually lands in the CDM (a hint; the vocabulary's domain_id decides).
DOMAIN = {"disease": "Condition", "phenotype": "Condition", "medical_action": "Procedure"}
# The prefix OMOP writes in front of the code, if any (HPO concept codes are written "HP:0001250").
CODE_PREFIX = {"HPO": "HP:", "Mondo": "MONDO:"}

COLUMNS = [
    "source_code",
    "source_concept_id",
    "source_vocabulary_id",
    "source_code_description",
    "target_concept_id",
    "target_vocabulary_id",
    "valid_start_date",
    "valid_end_date",
    "invalid_reason",
]


def _code(vocabulary: str, local: str) -> str:
    return CODE_PREFIX.get(vocabulary, "") + local


def run_to_omop(run: AnalysisResult) -> dict[str, Any]:
    """{'source_to_concept_map': [...rows], 'not_exported': [...], 'note': ...}"""
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for a in run.annotations:
        if not a.curie:
            continue
        if a.id_check not in {"valid", "replaced", None}:
            skipped.append({"id": a.curie, "mention": a.mention, "why": f"id_check is {a.id_check}"})
            continue
        if a.kind not in DOMAIN:
            skipped.append({"id": a.curie, "mention": a.mention, "why": f"{a.kind} terms have no OMOP condition code"})
            continue
        prefix, local = a.curie.split(":", 1)
        pairs = []
        if prefix.upper() in OWN_PREFIX:
            pairs.append((OWN_PREFIX[prefix.upper()], local))
        for system, codes in a.codes.items():
            if system in VOCABULARY:
                pairs += [(VOCABULARY[system], c) for c in codes]
        before = len(rows)
        for vocabulary, c in pairs:
            code = _code(vocabulary, c.split(":")[-1] if vocabulary in CODE_PREFIX else c)
            if (vocabulary, code) in seen:
                continue
            seen.add((vocabulary, code))
            rows.append(
                {
                    "source_code": code,
                    "source_concept_id": 0,
                    "source_vocabulary_id": vocabulary,
                    "source_code_description": a.label or a.mention,
                    "target_concept_id": 0,
                    "target_vocabulary_id": "None",  # the CDM's vocabulary of concept 0, "No matching concept"
                    "valid_start_date": "1970-01-01",
                    "valid_end_date": "2099-12-31",
                    "invalid_reason": None,
                    # Not CDM columns: where the row came from (dropped by to_csv).
                    "biogrounder_id": a.curie,
                    "domain_hint": DOMAIN[a.kind],
                }
            )
        if len(rows) == before and not pairs:
            skipped.append({"id": a.curie, "mention": a.mention, "why": "no code in an OMOP vocabulary"})
    return {
        "source_to_concept_map": rows,
        "not_exported": skipped,
        "note": "target_concept_id 0 means not mapped yet. Fill the concept IDs from your own Athena vocabulary "
        "download (biogrounder export RUN --format omop --athena <folder>).",
    }


def _read_tsv(path: Path):
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    with path.open(encoding="utf-8", newline="") as fh:
        yield from csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)


def map_with_athena(export: dict[str, Any], athena: Path) -> dict[str, Any]:
    """Fill source_concept_id and target_concept_id from an Athena download (CONCEPT.csv and
    CONCEPT_RELATIONSHIP.csv, tab-separated, as Athena ships them). Reads them once, streaming."""
    rows = export["source_to_concept_map"]
    wanted = {(r["source_vocabulary_id"], r["source_code"]) for r in rows}
    # HPO and Mondo codes may be written with or without their prefix, depending on the vocabulary release.
    for v, c in list(wanted):
        if v in CODE_PREFIX and c.startswith(CODE_PREFIX[v]):
            wanted.add((v, c[len(CODE_PREFIX[v]) :]))
    # Three streaming passes, keeping only the concepts this export needs: a full download has millions.
    source_ids: dict[tuple[str, str], str] = {}
    for c in _read_tsv(athena / "CONCEPT.csv"):
        key = (c["vocabulary_id"], c["concept_code"])
        if key in wanted:
            source_ids[key] = c["concept_id"]
    maps_to: dict[str, str] = {}
    source_set = set(source_ids.values())
    for r in _read_tsv(athena / "CONCEPT_RELATIONSHIP.csv"):
        if r["relationship_id"] == "Maps to" and r["concept_id_1"] in source_set and not r.get("invalid_reason"):
            maps_to.setdefault(r["concept_id_1"], r["concept_id_2"])
    needed = source_set | set(maps_to.values())
    concepts: dict[str, dict[str, str]] = {}
    for c in _read_tsv(athena / "CONCEPT.csv"):
        if c["concept_id"] in needed and c.get("standard_concept") == "S" and not c.get("invalid_reason"):
            concepts[c["concept_id"]] = {"vocabulary_id": c["vocabulary_id"], "domain_id": c["domain_id"]}
    mapped = 0
    for row in rows:
        v, code = row["source_vocabulary_id"], row["source_code"]
        sid = source_ids.get((v, code)) or source_ids.get((v, code[len(CODE_PREFIX.get(v, "")) :]))
        if not sid:
            continue
        row["source_concept_id"] = int(sid)
        target = sid if sid in concepts else maps_to.get(sid)
        if target and target in concepts:
            row["target_concept_id"] = int(target)
            row["target_vocabulary_id"] = concepts[target]["vocabulary_id"]
            row["domain_hint"] = concepts[target]["domain_id"]
            mapped += 1
    export["note"] = f"{mapped} of {len(rows)} codes mapped to a standard OMOP concept with your Athena vocabularies."
    return export


def to_csv(rows: list[dict[str, Any]]) -> str:
    """The CDM's SOURCE_TO_CONCEPT_MAP columns only, tab-separated like the OMOP vocabulary files."""
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=COLUMNS, delimiter="\t", extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in COLUMNS})
    return out.getvalue()
