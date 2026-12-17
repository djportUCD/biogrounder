"""Export a run as a KGX knowledge graph (Biolink Model), the format Monarch and NCATS Translator use.

Nodes are the grounded terms. Edges carry their provenance the Biolink way: who asserted it
(primary_knowledge_source, an infores ID), how (agent_type) and what kind of statement it is
(knowledge_level). Following the Monarch SOP, statements a language model inferred are flagged as
AI-generated. See https://biolink.github.io/kgx/ and https://biolink.github.io/biolink-model/.
"""

from __future__ import annotations

import json
from typing import Any

from .models import AnalysisResult
from .validation import norm

CATEGORY = {
    "disease": "biolink:Disease",
    "phenotype": "biolink:PhenotypicFeature",
    "biological_process": "biolink:BiologicalProcess",
    "molecular_function": "biolink:MolecularActivity",
    "cellular_component": "biolink:CellularComponent",
    "pathway": "biolink:Pathway",
    "anatomy": "biolink:AnatomicalEntity",
    "cell_type": "biolink:Cell",
    "cell_line": "biolink:CellLine",
    "chemical": "biolink:ChemicalEntity",
    "gene": "biolink:Gene",
    "organism": "biolink:OrganismTaxon",
    "medical_action": "biolink:Procedure",
}
PREFIX_CATEGORY = {
    "MONDO": "biolink:Disease",
    "DOID": "biolink:Disease",
    "HP": "biolink:PhenotypicFeature",
    "MP": "biolink:PhenotypicFeature",
    "HGNC": "biolink:Gene",
    "MGI": "biolink:Gene",
    "NCBIGENE": "biolink:Gene",
    "MAXO": "biolink:Procedure",
    "CHEBI": "biolink:ChemicalEntity",
    "DBSNP": "biolink:SequenceVariant",
}

# PubTator3 relation types -> Biolink predicates (the original type is kept as original_predicate).
PUBTATOR_PREDICATE = {
    "treat": "biolink:treats_or_applied_or_studied_to_treat",
    "cause": "biolink:causes",
    "associate": "biolink:associated_with",
    "interact": "biolink:interacts_with",
    "bind": "biolink:interacts_with",
    "drug_interact": "biolink:interacts_with",
    "positive_correlate": "biolink:positively_correlated_with",
    "negative_correlate": "biolink:negatively_correlated_with",
    "prevent": "biolink:preventative_for_condition",
}
MONARCH = "infores:monarchinitiative"


def _edge(subject: str, predicate: str, obj: str, **extra: Any) -> dict:
    return {
        "id": f"{subject}|{predicate}|{obj}",
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        **{k: v for k, v in extra.items() if v not in (None, [], "")},
    }


def run_to_kgx(run: AnalysisResult) -> dict[str, list[dict]]:
    nodes: dict[str, dict] = {}

    def node(curie: str, name: str | None, category: str | None, **extra: Any) -> None:
        if not curie or ":" not in curie or curie.startswith("http"):
            return
        cat = category or PREFIX_CATEGORY.get(curie.split(":")[0].upper(), "biolink:NamedThing")
        current = nodes.setdefault(curie, {"id": curie, "name": name or "", "category": [cat]})
        if name and not current["name"]:
            current["name"] = name
        current.update({k: v for k, v in extra.items() if v})

    edges: list[dict] = []
    by_mention: dict[str, str] = {}
    for a in run.annotations:
        if not a.curie:
            continue
        node(a.curie, a.label, CATEGORY.get(a.kind), xref=a.xrefs or None, ai_inferred=a.implied or None)
        by_mention[norm(a.mention)] = a.curie
        for c in a.counterpart_of:  # the text's own gene, which the chosen one is the counterpart of
            node(c.gene, f"{c.symbol} ({c.species})", "biolink:Gene", in_taxon=[c.taxon])
            edges.append(
                _edge(
                    a.curie,
                    "biolink:orthologous_to",
                    c.gene,
                    knowledge_level="knowledge_assertion",
                    agent_type="automated_agent",
                    primary_knowledge_source="infores:ncbi-gene",
                )
            )
        for other in a.other_mentions:  # a second phrase of the text that was given the same ID
            by_mention.setdefault(norm(other), a.curie)
        for r in a.related:
            rid, src = r.get("id") or "", r.get("source")
            if src == "monarch" and rid:
                node(rid, r.get("label"), None)
                subj, obj = (a.curie, rid) if r.get("relation") == "causes" else (rid, a.curie)
                edges.append(
                    _edge(
                        subj,
                        "biolink:causes",
                        obj,
                        knowledge_level="knowledge_assertion",
                        agent_type="manual_agent",
                        primary_knowledge_source=MONARCH,
                    )
                )
            elif src == "maxo-annotations" and rid:
                node(rid, r.get("label"), "biolink:Procedure")
                predicate = (
                    "biolink:treats_or_applied_or_studied_to_treat"
                    if r.get("relation") == "treats"
                    else "biolink:related_to"
                )
                edges.append(
                    _edge(
                        rid,
                        predicate,
                        a.curie,
                        original_predicate=r.get("relation"),
                        publications=[r["reference"]] if r.get("reference") else None,
                        has_evidence=r.get("evidence"),
                        knowledge_level="knowledge_assertion",
                        agent_type="manual_agent",
                        primary_knowledge_source=MONARCH,
                        qualifiers={"for_phenotype": r["for_phenotype"]} if r.get("for_phenotype") else None,
                    )
                )
    for c in run.literature_connections:
        s, o = c.get("subject_id"), c.get("object_id")
        if not (s and o):
            continue
        node(s, c.get("subject"), None)
        node(o, c.get("object"), None)
        edges.append(
            _edge(
                s,
                PUBTATOR_PREDICATE.get(c["relation"], "biolink:related_to"),
                o,
                original_predicate=c["relation"],
                publication_count=c.get("publications"),
                publications=[f"PMID:{p['pmid']}" for p in c.get("example_papers", []) if p.get("pmid")],
                knowledge_level="not_provided",
                agent_type="text_mining_agent",
                primary_knowledge_source="infores:pubtator",
            )
        )
    for rel in run.relations:  # statements the language model read from the text, mapped onto grounded terms
        s, o = by_mention.get(norm(rel.subject)), by_mention.get(norm(rel.object))
        if s and o and s != o:
            edges.append(
                _edge(
                    s,
                    "biolink:related_to",
                    o,
                    original_predicate=rel.predicate,
                    knowledge_level="prediction",
                    agent_type="automated_agent",
                    ai_generated=True,
                    supporting_text=rel.evidence or None,
                    primary_knowledge_source="infores:biogrounder",
                )
            )
    return {"nodes": list(nodes.values()), "edges": _numbered(edges)}


def _numbered(edges: list[dict]) -> list[dict]:
    """KGX edge ids must be unique. What is said twice (a gene and its disease each name the other) is given
    once; two different statements about the same terms ('inhibits' and 'binds') are both kept, the second
    with a number after its id."""
    out: dict[str, dict] = {}
    said = set()
    for e in edges:
        statement = json.dumps(
            [e["id"], e["primary_knowledge_source"], e.get("original_predicate"), e.get("qualifiers")]
        )
        if statement in said:
            continue
        said.add(statement)
        name, n = e["id"], 2
        while name in out:
            name, n = f"{e['id']}#{n}", n + 1
        out[name] = e | {"id": name}
    return list(out.values())


def as_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
