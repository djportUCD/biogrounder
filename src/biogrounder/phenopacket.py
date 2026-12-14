"""Export a run as a GA4GH Phenopacket (schema v2.0), the exchange format for a case's phenotypes,
diseases, genes and treatments (https://phenopacket-schema.readthedocs.io/en/latest/).

A run describes a text, not a patient, so the phenopacket's subject is that description: its
phenotypes are the grounded phenotype terms, its diseases the grounded diseases, its candidate genes
the grounded genes, and its medical actions the grounded MAxO terms. Every term carries the words in
the text that support it as evidence. Only verified IDs go in: a term whose ID is obsolete or could not
be verified is listed under `left_out` instead.
"""

from __future__ import annotations

from typing import Any

from . import __version__
from .models import AnalysisResult, Annotation

SCHEMA_VERSION = "2.0"

# The ontologies a phenopacket may cite, with their names and IRI prefixes (metaData.resources).
RESOURCES = {
    "HP": (
        "hp",
        "Human Phenotype Ontology",
        "http://purl.obolibrary.org/obo/hp.owl",
        "http://purl.obolibrary.org/obo/HP_",
    ),
    "MP": (
        "mp",
        "Mammalian Phenotype Ontology",
        "http://purl.obolibrary.org/obo/mp.owl",
        "http://purl.obolibrary.org/obo/MP_",
    ),
    "MONDO": (
        "mondo",
        "Mondo Disease Ontology",
        "http://purl.obolibrary.org/obo/mondo.obo",
        "http://purl.obolibrary.org/obo/MONDO_",
    ),
    "DOID": (
        "doid",
        "Human Disease Ontology",
        "http://purl.obolibrary.org/obo/doid.owl",
        "http://purl.obolibrary.org/obo/DOID_",
    ),
    "OMIM": ("omim", "Online Mendelian Inheritance in Man", "https://www.omim.org", "https://www.omim.org/entry/"),
    "ORPHA": (
        "orpha",
        "Orphanet Rare Disease Ontology",
        "https://www.orpha.net",
        "https://www.orpha.net/en/disease/detail/",
    ),
    "MAXO": (
        "maxo",
        "Medical Action Ontology",
        "http://purl.obolibrary.org/obo/maxo.owl",
        "http://purl.obolibrary.org/obo/MAXO_",
    ),
    "NCBIGENE": ("ncbigene", "NCBI Gene", "https://www.ncbi.nlm.nih.gov/gene", "https://www.ncbi.nlm.nih.gov/gene/"),
    "HGNC": ("hgnc", "HUGO Gene Nomenclature Committee", "https://www.genenames.org", "https://identifiers.org/hgnc:"),
    "MGI": (
        "mgi",
        "Mouse Genome Informatics",
        "http://www.informatics.jax.org",
        "http://www.informatics.jax.org/marker/MGI:",
    ),
    "NCBITAXON": (
        "ncbitaxon",
        "NCBI organismal classification",
        "http://purl.obolibrary.org/obo/ncbitaxon.owl",
        "http://purl.obolibrary.org/obo/NCBITaxon_",
    ),
    "UBERON": (
        "uberon",
        "Uber-anatomy ontology",
        "http://purl.obolibrary.org/obo/uberon.owl",
        "http://purl.obolibrary.org/obo/UBERON_",
    ),
    "ECO": (
        "eco",
        "Evidence and Conclusion Ontology",
        "http://purl.obolibrary.org/obo/eco.owl",
        "http://purl.obolibrary.org/obo/ECO_",
    ),
}

# How each term was asserted: picked automatically, or confirmed by a person.
AUTOMATIC = {"id": "ECO:0000501", "label": "evidence used in automatic assertion"}
MANUAL = {"id": "ECO:0000352", "label": "evidence used in manual assertion"}

USABLE = {"valid", "replaced", None}  # id_check values whose ID can go in (replaced IDs are already updated)


def _term(a: Annotation) -> dict[str, str]:
    return {"id": a.curie or "", "label": a.label or a.mention}


def _evidence(a: Annotation, run: AnalysisResult) -> list[dict[str, Any]]:
    code = MANUAL if run.status == "reviewed" else AUTOMATIC
    quote = a.evidence or a.mention
    return [{"evidenceCode": code, "reference": {"id": f"biogrounder:{run.run_id}", "description": quote}}]


def run_to_phenopacket(run: AnalysisResult) -> dict[str, Any]:
    """{'phenopacket': {...}, 'left_out': [...]}: the run as a Phenopacket v2, and the terms that could not go in."""
    subject_id = f"{run.run_id}-subject"
    features, diseases, genes, actions, taxonomy = [], [], [], [], None
    left_out: list[dict[str, str]] = []
    prefixes: set[str] = set()

    for a in run.annotations:
        if not a.curie:
            continue
        if a.id_check not in USABLE:
            left_out.append({"id": a.curie, "mention": a.mention, "why": f"id_check is {a.id_check}"})
            continue
        prefix = a.curie.split(":", 1)[0].upper()
        if a.kind == "phenotype":
            features.append({"type": _term(a), "evidence": _evidence(a, run)})
        elif a.kind == "disease":
            diseases.append({"term": _term(a)})
        elif a.kind == "gene" and a.counterpart_of:  # a gene of another species than the subject's
            own = ", ".join(f"{c.species} {c.symbol} ({c.gene})" for c in a.counterpart_of)
            left_out.append({"id": a.curie, "mention": a.mention, "why": f"the counterpart of the subject's own {own}"})
            continue
        elif a.kind == "gene":
            genes.append({"valueId": a.curie, "symbol": a.label or a.mention})
        elif a.kind == "medical_action":
            actions.append({"procedure": {"code": _term(a)}})
        elif a.kind == "organism" and prefix == "NCBITAXON" and taxonomy is None:
            taxonomy = _term(a)
        else:
            left_out.append(
                {"id": a.curie, "mention": a.mention, "why": f"a phenopacket has no place for {a.kind} terms"}
            )
            continue
        prefixes.add(prefix)

    subject: dict[str, Any] = {"id": subject_id}
    if taxonomy:
        subject["taxonomy"] = taxonomy
    packet: dict[str, Any] = {"id": run.run_id, "subject": subject}
    if features:
        packet["phenotypicFeatures"] = features
    if diseases:
        packet["diseases"] = diseases
    if genes and diseases:
        # One interpretation: the described disease, with each named gene as a candidate.
        diagnosis = {
            "disease": diseases[0]["term"],
            "genomicInterpretations": [
                {"subjectOrBiosampleId": subject_id, "interpretationStatus": "CANDIDATE", "gene": g} for g in genes
            ],
        }
        packet["interpretations"] = [
            {"id": f"{run.run_id}-interpretation", "progressStatus": "UNKNOWN_PROGRESS", "diagnosis": diagnosis}
        ]
    elif genes:  # a phenopacket names genes only within a diagnosis, and a diagnosis needs a disease
        prefixes.difference_update({"NCBIGENE", "HGNC", "MGI"})
        left_out += [
            {"id": g["valueId"], "mention": g["symbol"], "why": "genes go under a diagnosis; the text names no disease"}
            for g in genes
        ]
    if actions:
        packet["medicalActions"] = actions

    if features:
        prefixes.add("ECO")
    resources = []
    for p in sorted(prefixes):
        if p in RESOURCES:
            rid, name, url, iri = RESOURCES[p]
            resources.append(
                {
                    "id": rid,
                    "name": name,
                    "url": url,
                    "version": "unknown",  # the services report current releases, not version numbers
                    "namespacePrefix": "NCBITaxon" if p == "NCBITAXON" else ("NCBIGene" if p == "NCBIGENE" else p),
                    "iriPrefix": iri,
                }
            )
    packet["metaData"] = {
        "created": run.created if run.created.endswith("Z") or "+" in run.created else run.created + "Z",
        "createdBy": f"biogrounder {__version__}",
        "resources": resources,
        "phenopacketSchemaVersion": SCHEMA_VERSION,
        "externalReferences": [
            {
                "id": f"biogrounder:{run.run_id}",
                "description": "Derived from a text description, not a patient record: "
                + (run.summary or run.text)[:300],
            }
        ],
    }
    return {"phenopacket": packet, "left_out": left_out}
