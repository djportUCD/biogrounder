"""Offline fixtures: a temp copy of knowledge/, a fake OLS + MyGene (respx), a fake Anthropic API."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import respx
from httpx import Response

REPO = Path(__file__).resolve().parents[1]

# A miniature ontology service: enough terms for the tests, in OLS4's response shapes.
TERMS = {
    "MONDO:0010679": {
        "label": "Duchenne muscular dystrophy",
        "onto": "mondo",
        "syn": ["DMD", "muscular dystrophy, Duchenne type"],
        "desc": "A neuromuscular disease with rapidly progressive muscle weakness.",
        "xrefs": [
            "DOID:11723",
            "MESH:D020388",
            "OMIM:310200",
            "Orphanet:98896",
            "ICD10CM:G71.01",
            "UMLS:C0013264",
            "SCTID:76670001",
            "NCIT:C75489",
        ],
    },
    "MONDO:1010199": {
        "label": "muscular dystrophy, Duchenne type, non-human animal",
        "onto": "mondo",
        "syn": [],
        "desc": "Duchenne type in non-human animals.",
        "xrefs": [],
    },
    "DOID:11723": {
        "label": "Duchenne muscular dystrophy",
        "onto": "doid",
        "syn": [],
        "desc": "A muscular dystrophy.",
        "xrefs": [],
    },
    "GO:0042383": {
        "label": "sarcolemma",
        "onto": "go",
        "syn": [],
        "desc": "The outer membrane of a muscle cell.",
        "xrefs": [],
        "ns": "cellular_component",
    },
    "HP:0001324": {
        "label": "Muscle weakness",
        "onto": "hp",
        "syn": ["Muscular weakness"],
        "desc": "Reduced strength.",
        "xrefs": [],
    },
    "MP:0001261": {"label": "obese", "onto": "mp", "syn": ["obesity"], "desc": "Excess body fat.", "xrefs": []},
    "HP:0001513": {"label": "Obesity", "onto": "hp", "syn": [], "desc": "Excess body fat.", "xrefs": []},
    "HP:0003701": {
        "label": "Proximal muscle weakness",
        "onto": "hp",
        "syn": [],
        "desc": "Weakness of proximal muscles.",
        "xrefs": [],
    },
    "HP:0003202": {"label": "Skeletal muscle atrophy", "onto": "hp", "syn": [], "desc": "Muscle wasting.", "xrefs": []},
    "HP:0003011": {"label": "Abnormality of the musculature", "onto": "hp", "syn": [], "desc": "", "xrefs": []},
    # An obsolete term with an official replacement, as OLS reports it.
    "GO:0005636": {
        "label": "obsolete sarcolemma membrane",
        "onto": "go",
        "syn": [],
        "desc": "",
        "xrefs": [],
        "obsolete": True,
        "replaced_by": "http://purl.obolibrary.org/obo/GO_0042383",
        "ns": "cellular_component",
    },
    # GO says it is too general to annotate with.
    "GO:0009987": {
        "label": "cellular process",
        "onto": "go",
        "syn": [],
        "desc": "",
        "xrefs": [],
        "ns": "biological_process",
        "subsets": ["gocheck_do_not_annotate", "goslim_plant"],
    },
    "GO:0005488": {"label": "binding", "onto": "go", "syn": [], "desc": "", "xrefs": [], "ns": "molecular_function"},
    # Kept in HP, but not under Phenotypic abnormality.
    "HP:0000006": {"label": "Autosomal dominant inheritance", "onto": "hp", "syn": [], "desc": "", "xrefs": []},
}

# is_a parents, for near-miss scoring (OLS hierarchicalParents / hierarchicalAncestors).
PARENTS = {
    "HP:0003701": ["HP:0001324"],
    "HP:0001324": ["HP:0003011"],
    "HP:0003202": ["HP:0003011"],
    "HP:0003011": ["HP:0000118"],  # Phenotypic abnormality
    "HP:0001513": ["HP:0000118"],
    "HP:0000006": ["HP:0000005"],  # Mode of inheritance
}


def _ancestors(curie: str) -> list[str]:
    out, todo = [], list(PARENTS.get(curie, []))
    while todo:
        c = todo.pop()
        if c not in out:
            out.append(c)
            todo += PARENTS.get(c, [])
    return out


SEARCH = {
    "duchenne muscular dystrophy": ["MONDO:0010679", "DOID:11723", "MONDO:1010199"],
    "sarcolemma": ["GO:0042383"],
    "muscle weakness": ["HP:0001324"],
    "obesity": ["HP:0001513", "MP:0001261"],
}


def _doc(curie: str) -> dict:
    t = TERMS[curie]
    return {
        "obo_id": curie,
        "label": t["label"],
        "ontology_name": t["onto"],
        "synonym": t["syn"],
        "description": [t["desc"]],
        "short_form": curie.replace(":", "_"),
        "type": "class",
    }


def _term_payload(curie: str) -> dict:
    t = TERMS[curie]
    return {
        "_embedded": {
            "terms": [
                {
                    "obo_id": curie,
                    "label": t["label"],
                    "ontology_name": t["onto"],
                    "synonyms": t["syn"],
                    "description": [t["desc"]],
                    "annotation": {"database_cross_reference": t["xrefs"]}
                    | ({"has_obo_namespace": [t["ns"]]} if t.get("ns") else {}),
                    "obo_xref": [],
                    "is_obsolete": t.get("obsolete", False),
                    "term_replaced_by": t.get("replaced_by"),
                    "is_defining_ontology": True,
                    "iri": f"http://purl.obolibrary.org/obo/{curie.replace(':', '_')}",
                    "in_subset": t.get("subsets", []),
                }
            ]
        }
    }


def ols_search(request):
    q = request.url.params.get("q", "").lower()
    allowed = set(request.url.params.get("ontology", "").split(","))
    if request.url.params.get("exact") == "true":  # like OLS: the label or a synonym is exactly the phrase
        ids = [
            c
            for c, t in TERMS.items()
            if t["onto"] in allowed and q in {t["label"].lower(), *(x.lower() for x in t["syn"])}
        ]
    else:
        ids = [c for c in SEARCH.get(q, []) if TERMS[c]["onto"] in allowed]
    return Response(200, json={"response": {"docs": [_doc(c) for c in ids], "numFound": len(ids)}})


def ols_hierarchy(request):
    from urllib.parse import unquote

    path = request.url.raw_path.decode()
    iri = unquote(unquote(path.split("/terms/")[1].split("/")[0]))
    curie = iri.rsplit("/", 1)[-1].replace("_", ":", 1)
    ids = PARENTS.get(curie, []) if path.split("?")[0].endswith("hierarchicalParents") else _ancestors(curie)
    return Response(
        200,
        json={
            "_embedded": {"terms": [{"obo_id": c, "label": TERMS.get(c, {}).get("label", "")} for c in ids]},
            "page": {"size": 200, "totalElements": len(ids), "totalPages": 1, "number": 0},
        },
    )


def ols_term(request):
    curie = request.url.params.get("obo_id", "")
    if curie not in TERMS:
        return Response(200, json={"page": {"totalElements": 0}})
    return Response(200, json=_term_payload(curie))


ABCB11 = [
    {"entrezgene": "27413", "symbol": "Abcb11", "name": "ATP-binding cassette B11", "taxid": 10090, "alias": ["Bsep"]},
    {"entrezgene": "8647", "symbol": "ABCB11", "name": "ATP binding cassette B11", "taxid": 9606, "alias": ["BSEP"]},
]
# What NCBI pairs: (gene, taxon asked for) -> the gene of that taxon.
ORTHOLOGS = {
    ("27413", "10116"): {"gene_id": "83569", "symbol": "Abcb11", "tax_id": "10116", "taxname": "Rattus norvegicus"},
    ("8647", "10116"): {"gene_id": "83569", "symbol": "Abcb11", "tax_id": "10116", "taxname": "Rattus norvegicus"},
    ("27413", "9823"): {"gene_id": "100518154", "symbol": "ABCB11", "tax_id": "9823", "taxname": "Sus scrofa"},
    # The rat gene's own counterparts in the species genes are searched in.
    ("83569", "9606"): {"gene_id": "8647", "symbol": "ABCB11", "tax_id": "9606", "taxname": "Homo sapiens"},
    ("83569", "10090"): {"gene_id": "27413", "symbol": "Abcb11", "tax_id": "10090", "taxname": "Mus musculus"},
}


def ncbi_orthologs(request):
    gene = request.url.path.split("/")[-2]
    found = [ORTHOLOGS[gene, t] for t in request.url.params.get_list("taxon_filter") if (gene, t) in ORTHOLOGS]
    return Response(200, json={"reports": [{"gene": g, "query": [gene]} for g in found]} if found else {})


def mygene(request):
    q = request.url.params.get("q", "")
    if "BSEP" in q.upper():
        return Response(200, json={"hits": ABCB11})
    if "DMD" in q.upper() or "HGNC:2928" in q or "ENSG00000198947" in q:
        hits = [
            {"_id": "1756", "entrezgene": "1756", "symbol": "DMD", "name": "dystrophin", "taxid": 9606, "HGNC": "2928"}
        ]
    else:
        hits = []
    return Response(200, json={"hits": hits})


def mygene_by_id(request):
    if request.url.path.endswith("/1756"):
        return Response(
            200,
            json={
                "_id": "1756",
                "entrezgene": "1756",
                "symbol": "DMD",
                "name": "dystrophin",
                "taxid": 9606,
                "HGNC": "2928",
                "uniprot": {"Swiss-Prot": "P11532"},
            },
        )
    for gene in ABCB11:
        if request.url.path.endswith("/" + gene["entrezgene"]):
            return Response(200, json=gene)
    return Response(404, json={"success": False})


# ---------------------------------------------------------------- miniature outside services
def mydisease(request):
    q = request.url.params.get("q", "").lower()
    dmd = {
        "_id": "MONDO:0010679",
        "mondo": {
            "mondo": "MONDO:0010679",
            "label": "Duchenne muscular dystrophy",
            "xrefs": {"doid": ["DOID:11723"], "mesh": ["D020388"]},
        },
    }
    hits = (
        [dmd] if ("duchenne" in q or "d020388" in q or q.endswith(("omim:310200", "icd10cm:g71"))) else []
    )  # G71.01 itself is not listed: the parent is
    return Response(200, json={"hits": hits})


def monarch(request):
    q = request.url.params.get("q", "").lower()
    items = []
    if "duchenne" in q:
        items = [
            {"id": "MONDO:0010679", "name": "Duchenne muscular dystrophy", "synonym": ["DMD"], "xref": ["DOID:11723"]}
        ]
    if "muscle weakness" in q:  # a zebrafish phenotype: not an ontology the phenotype kind allows
        items = [{"id": "ZP:0001511", "name": "muscle decreased strength, abnormal", "synonym": ["muscle weakness"]}]
    return Response(200, json={"items": items})


MONARCH_ENTITIES = {  # shaped like api-v3.monarchinitiative.org/v3/api/entity/{id}
    "MONDO:0010679": {
        "id": "MONDO:0010679",
        "name": "Duchenne muscular dystrophy",
        "xref": ["DOID:11723", "NANDO:1200488", "OMIM:310200", "Orphanet:98896", "UMLS:C0013264"],
        "mappings": [{"id": "SCTID:76670001", "url": "x"}, {"id": "NCIT:C75482", "url": "x"}],
        "causal_gene": [{"id": "HGNC:2928", "name": "DMD", "category": "biolink:Gene"}],
        "causes_disease": None,
    },
    "HGNC:2928": {
        "id": "HGNC:2928",
        "name": "DMD",
        "xref": ["ENSEMBL:ENSG00000198947", "OMIM:300377"],
        "mappings": [{"id": "NCBIGene:1756", "url": "x"}, {"id": "UniProtKB:P11532", "url": "x"}],
        "causes_disease": [
            {"id": "MONDO:0010679", "name": "Duchenne muscular dystrophy"},
            {"id": "MONDO:0010311", "name": "Becker muscular dystrophy"},
        ],
        "causal_gene": None,
    },
}


# Monarch semantic similarity (Jaccard over PHENIO), for the pairs the tests use.
SEMSIM = {("HP:0001324", "HP:0003701"): 0.971, ("MP:0000747", "HP:0003701"): 0.62, ("HP:0001513", "HP:0003701"): 0.21}


def monarch_semsim_compare(request):
    subjects, objects = (x.split(",") for x in request.url.path.split("/semsim/compare/")[1].split("/"))
    best = {}
    for s_ in subjects:
        scored = [(1.0 if s_ == o else SEMSIM.get((s_, o), 0.1), o) for o in objects]
        score, o = max(scored)
        best[s_] = {
            "match_source": s_,
            "match_target": o,
            "match_target_label": LABELS.get(o, ""),
            "score": score,
            "match_subsumer": None,
        }
    return Response(200, json={"subject_best_matches": best})


LABELS = {
    "HP:0003701": "Proximal muscle weakness",
    "HP:0003202": "Skeletal muscle atrophy",
    "HP:0001270": "Motor delay",
}
# Curated phenotype profiles, shaped like /v3/api/association?subject=..&category=..PhenotypicFeatureAssociation
PROFILES = {"MONDO:0010679": ["HP:0003701", "HP:0003202", "HP:0001270"], "HGNC:2928": ["HP:0003701", "HP:0003202"]}


def monarch_association(request):
    subject, category = request.url.params.get("subject"), request.url.params.get("category", "")
    rows = (
        [
            {"subject": subject, "object": o, "object_label": LABELS.get(o, ""), "category": category}
            for o in PROFILES.get(subject, [])
        ]
        if category.endswith("PhenotypicFeatureAssociation")
        else []
    )
    offset, limit = int(request.url.params.get("offset", 0)), int(request.url.params.get("limit", 20))
    return Response(200, json={"items": rows[offset : offset + limit], "total": len(rows)})  # paged


def monarch_semsim_search(request):
    body = json.loads(request.content)
    muscle = {"HP:0001324", "HP:0003701", "HP:0003202"} & set(body["termset"])
    if body["group"] == "Human Diseases" and muscle:
        ranked = [
            ("MONDO:0010679", "Duchenne muscular dystrophy", 13.9),
            ("MONDO:0010311", "Becker muscular dystrophy", 13.1),
        ]
    elif body["group"] == "Human Genes" and muscle:
        ranked = [("HGNC:2928", "DMD", 12.0)]
    else:
        ranked = [("MONDO:0005015", "diabetes mellitus", 5.0)]
    return Response(200, json=[{"subject": {"id": i, "name": n}, "score": sc} for i, n, sc in ranked])


def quickgo(request):
    gp, go = request.url.params.get("geneProductId"), request.url.params.get("goId")
    if gp == "UniProtKB:P11532" and go == "GO:0003779":  # dystrophin binds actin
        rows = [
            {
                "goId": "GO:0003779",
                "qualifier": "enables",
                "goEvidence": "IDA",
                "evidenceCode": "ECO:0000314",
                "reference": "PMID:1551113",
                "assignedBy": "UniProt",
            }
        ]
    elif gp == "UniProtKB:P11532" and go == "GO:0006096":  # glycolysis: curators say not
        rows = [
            {
                "goId": "GO:0006096",
                "qualifier": "NOT|involved_in",
                "goEvidence": "IDA",
                "reference": "PMID:1",
                "assignedBy": "test",
            }
        ]
    else:
        rows = []
    return Response(200, json={"numberOfHits": len(rows), "results": rows})


MAXO_TSV = (
    "disease_id\tdisease_name\tsource_id\tmaxo_id\tmaxo_name\thpo_id\trelation\tevidence\textension_id\textension_name\tcomment\tother\tauthor\tlast_updated\tcreated\n"
    "MONDO:0010679\tDuchenne muscular dystrophy\tPMID:20301468\tMAXO:0000011\tphysical therapy\tHP:0001324\ttreats\tTAS\t\t\t\t\tORCID:0000\t2024-01-01\t2023-01-01\n"
    "MONDO:0010679\tDuchenne muscular dystrophy\tPMID:20301468\tMAXO:0000059\tglucocorticoid therapy\tHP:0003701\ttreats\tTAS\t\t\t\t\tORCID:0000\t2024-01-01\t2023-01-01\n"
)
DISMECH_TSV = (
    "mondo_id\tmondo_label\tdismech_url\tdismech_definition\tdismech_exact_synonyms\tdismech_pmids\n"
    "MONDO:0010679\tDuchenne muscular dystrophy\thttps://dismech.monarchinitiative.org/pages/disorders/Duchenne.html"
    "\tLoss of dystrophin destabilises the sarcolemma.\tDMD\tPMID:3319190|PMID:2482925\n"
)

NAMO_YAML = """id: https://w3id.org/monarch-initiative/namo
prefixes:
  namo: https://w3id.org/monarch-initiative/namo/
classes:
  NamedThing:
    description: A generic grouping for any identifiable entity
  ModelSystem:
    is_a: NamedThing
  NAMModel:
    is_a: ModelSystem
    abstract: true
    description: A New Approach Methodology (NAM) model.
  CellularSystem:
    is_a: NAMModel
    abstract: true
  ThreeDCellCulture:
    is_a: CellularSystem
    description: Three-dimensional cell culture systems including spheroids and organoids.
  Organoid:
    is_a: ThreeDCellCulture
    description: A 3D cell culture system that self-organizes to recapitulate key structures of an organ.
    exact_mappings: [MISpheroID:organoid]
  MicrophysiologicalSystem:
    is_a: NAMModel
    abstract: true
  OrganOnChip:
    is_a: MicrophysiologicalSystem
    description: A model system that simulates the physiological functions of an organ using a microfluidic device.
    exact_mappings: [ISO10991:organ_on_chip]
  Gene:
    is_a: NamedThing
    description: A gene entity with identifiers and expression information.
"""


def monarch_entity(request):
    rec = MONARCH_ENTITIES.get(request.url.path.rsplit("/", 1)[-1])
    return Response(200, json=rec) if rec else Response(404, json={"detail": "not found"})


def mychem(request):
    if 'chebi.id:"CHEBI:15365"' in request.url.params.get("q", ""):  # aspirin: MeSH lives in other sources
        return Response(200, json={"hits": [{"umls": {"mesh": "D001241"}, "pharmgkb": {"xrefs": {"mesh": "D001241"}}}]})
    if "60-18-4" in request.url.params.get("q", ""):
        return Response(
            200,
            json={
                "hits": [
                    {
                        "chebi": [
                            {"id": "CHEBI:17895", "name": "L-tyrosine"},
                            {"id": "CHEBI:58315", "name": "L-tyrosine zwitterion"},
                        ],
                        "pubchem": {"cid": 6057},
                    }
                ]
            },
        )
    return Response(200, json={"hits": []})


def reactome_search(request):
    q = request.url.params.get("query", "").lower()
    entries = []
    if "thyroid" in q:
        entries = [
            {
                "stId": "R-HSA-209968",
                "name": '<span class="highlighting">Thyroxine</span> biosynthesis',
                "summation": "Thyroid hormones are made by iodination of tyrosines.",
            }
        ]
    return Response(200, json={"results": [{"entries": entries}]})


def reactome_get(request):
    if request.url.path.endswith("/R-HSA-209968"):
        return Response(
            200,
            json={"stId": "R-HSA-209968", "displayName": "Thyroxine biosynthesis", "name": ["Thyroxine biosynthesis"]},
        )
    return Response(404, json={"code": 404})


def eutils(request):
    if request.url.path.endswith("esearch.fcgi"):
        ids = ["9913"] if request.url.params.get("term", "").lower() == "bovine" else []
        return Response(200, json={"esearchresult": {"idlist": ids}})
    ids = request.url.params.get("id", "").split(",")
    taxa = "".join(
        "<Taxon><TaxId>9913</TaxId><ScientificName>Bos taurus</ScientificName><OtherNames>"
        "<GenbankCommonName>domestic cattle</GenbankCommonName><CommonName>bovine</CommonName></OtherNames>"
        "<Rank>species</Rank><LineageEx><Taxon><TaxId>9903</TaxId><ScientificName>Bos</ScientificName></Taxon></LineageEx></Taxon>"
        for i in ids
        if i == "9913"
    )
    return Response(200, text=f"<?xml version='1.0'?><TaxaSet>{taxa}</TaxaSet>")


def pubtator(request):
    q, concept = request.url.params.get("query", "").lower(), request.url.params.get("concept")
    if concept == "DISEASE" and "duchenne" in q:
        return Response(
            200,
            json=[
                {
                    "_id": "@DISEASE_Muscular_Dystrophy_Duchenne",
                    "db": "ncbi_mesh",
                    "db_id": "D020388",
                    "name": "Muscular Dystrophy, Duchenne",
                }
            ],
        )
    if concept == "GENE" and q == "dmd":
        return Response(200, json=[{"_id": "@GENE_DMD", "db": "ncbi_gene", "db_id": "1756", "name": "DMD"}])
    if concept == "GENE" and q == "lep":  # like the real service: the symbol entity shows the mouse Gene ID
        return Response(
            200,
            json=[
                {"_id": "@GENE_LEP", "db": "ncbi_gene", "db_id": "16846", "name": "Lep"},
                {"_id": "@GENE_LEPR", "db": "ncbi_gene", "db_id": "24536", "name": "Lepr"},
            ],
        )
    if concept == "DISEASE" and q == "obesity":
        return Response(
            200, json=[{"_id": "@DISEASE_Obesity", "db": "ncbi_mesh", "db_id": "D009765", "name": "Obesity"}]
        )
    if concept == "VARIANT" and q in ("rs113993960", "rs1139"):  # a longer number that begins with it comes too
        return Response(
            200,
            json=[
                {"_id": "@VARIANT_rs1139939601", "db": "litvar", "db_id": "rs1139939601##", "name": "rs1139939601"},
                {"_id": VARIANT, "db": "litvar", "db_id": "rs113993960##", "name": "c.508del"},
            ],
        )
    if concept == "VARIANT" and q.startswith("rs50"):  # variants it has an entry for, and no relations
        return Response(200, json=[{"_id": f"@VARIANT_{q}", "db": "litvar", "db_id": f"{q}##", "name": "p.X1Y"}])
    if concept == "CHEMICAL" and q == "metformin":
        return Response(
            200, json=[{"_id": "@CHEMICAL_Metformin", "db": "ncbi_mesh", "db_id": "D008687", "name": "Metformin"}]
        )
    if concept == "CHEMICAL" and q == "acetylsalicylic acid":  # several matches, no exact name: only MeSH can tell
        return Response(
            200,
            json=[
                {
                    "_id": "@CHEMICAL_Aspirin",
                    "db": "ncbi_mesh",
                    "db_id": "D001241",
                    "name": "Aspirin",
                    "match": "Multiple matches",
                }
            ],
        )
    return Response(200, json=[])


class PubTatorText:
    """Queued like the real service: the first retrieve says 'not ready' (404)."""

    def __init__(self):
        self.polls = 0
        self.texts: list[str] = []

    def request(self, request):
        from urllib.parse import parse_qs

        self.texts.append(parse_qs(request.content.decode())["text"][0])
        return Response(200, json={"id": "SESSION1"})

    def retrieve(self, request):
        self.polls += 1
        if self.polls == 1:
            return Response(404, text="[Warning] : The Result is not ready")
        if self.polls == 2:  # the live service has also said "not ready" with a 400 HTML page
            return Response(400, text="<!DOCTYPE html><html></html>")
        tab, nl = chr(9), chr(10)
        lines = [
            "00000|t|x",
            "00000|a|-NoAbstract-",
            tab.join(["00000", "0", "3", "DMD", "Gene", "1756"]),
            tab.join(["00000", "10", "37", "Duchenne muscular dystrophy", "Disease", "MESH:D020388"]),
            tab.join(["00000", "45", "56", "rs123456789", "SNP", "rs123456789"]),
        ]
        return Response(200, text=nl.join(lines) + nl)


def myvariant(request):
    q = request.url.params.get("q", "")
    if "rs113993960" in q:
        return Response(
            200,
            json={
                "hits": [
                    {
                        "_id": "chr7:g.117199646_117199648del",
                        "dbsnp": {"rsid": "rs113993960", "gene": [{"symbol": "CFTR"}]},
                        "clinvar": {
                            "rcv": [{"conditions": {"name": "Cystic fibrosis"}, "clinical_significance": "Pathogenic"}]
                        },
                    }
                ]
            },
        )
    return Response(200, json={"hits": []})


RELATION_CALLS: list[tuple] = []
VARIANT = "@VARIANT_p.F508del_CFTR_human"


def pubtator_relations(request):
    e1, e2 = request.url.params.get("e1"), request.url.params.get("e2")
    RELATION_CALLS.append((e1, e2, request.url.params.get("type")))
    lep, obesity, metformin = "@GENE_LEP", "@DISEASE_Obesity", "@CHEMICAL_Metformin"
    if {e1, e2} == {lep, obesity}:  # gene-disease rows run disease -> gene; 'associate' comes back both ways
        return Response(
            200,
            json=[
                {"type": "associate", "source": obesity, "target": lep, "publications": 5000},
                {"type": "associate", "source": lep, "target": obesity, "publications": 30},
                {"type": "stimulate", "source": obesity, "target": lep, "publications": 2},
            ],
        )
    if {e1, e2} == {metformin, obesity}:
        return Response(200, json=[{"type": "treat", "source": metformin, "target": obesity, "publications": 300}])
    if e1 == "@DISEASE_Muscular_Dystrophy_Duchenne" and e2 == "gene":  # all of a disease's gene neighbours
        return Response(
            200,
            json=[
                {"type": "associate", "source": e1, "target": "@GENE_DMD", "publications": 2977},
                {"type": "inhibit", "source": e1, "target": "@GENE_DMD", "publications": 642},
                {"type": "associate", "source": "@GENE_DMD", "target": e1, "publications": 10},
                {"type": "associate", "source": e1, "target": "@GENE_UTRN", "publications": 1},
            ],
        )
    duchenne = "@DISEASE_Muscular_Dystrophy_Duchenne"
    if VARIANT in (e1, e2) and {e1, e2} & {"disease", duchenne}:  # some rows have an older name, the other way round
        return Response(
            200,
            json=[
                {"type": "associate", "source": duchenne, "target": VARIANT, "publications": 786},
                {"type": "cause", "source": duchenne, "target": VARIANT, "publications": 677},
                {"type": "association", "source": VARIANT, "target": duchenne, "publications": 45},
                {"type": "positive_correlation", "source": VARIANT, "target": duchenne, "publications": 35},
                {"type": "negative_correlation", "source": VARIANT, "target": duchenne, "publications": 2},
            ],
        )
    if VARIANT in (e1, e2) and {e1, e2} & {"chemical", metformin}:
        return Response(200, json=[{"type": "inhibit", "source": metformin, "target": VARIANT, "publications": 159}])
    if {e1, e2} == {"@GENE_DMD", "@DISEASE_Muscular_Dystrophy_Duchenne"}:
        return Response(
            200,
            json=[
                {
                    "type": "cause",
                    "source": "@GENE_DMD",
                    "target": "@DISEASE_Muscular_Dystrophy_Duchenne",
                    "publications": 812,
                }
            ],
        )
    return Response(200, json=[])


def pubtator_search(request):  # the journal echoes the query, so tests can see what was asked
    return Response(
        200,
        json={
            "count": 812,
            "results": [
                {
                    "pmid": 1,
                    "title": "Dystrophin and DMD",
                    "journal": request.url.params.get("text"),
                    "date": "1990-01-01",
                }
            ],
        },
    )


class BioPortal:
    """Records the Authorization header so tests can check the key is sent (and only there)."""

    def __init__(self):
        self.auth: list[str] = []

    def annotator(self, request):
        self.auth.append(request.headers.get("Authorization", ""))
        return Response(
            200,
            json=[
                {
                    "annotatedClass": {
                        "@id": "http://purl.obolibrary.org/obo/MONDO_0010679",
                        "prefLabel": "Duchenne muscular dystrophy",
                    },
                    "annotations": [{"from": 10, "to": 35, "text": "DUCHENNE MUSCULAR DYSTROPHY"}],
                }
            ],
        )

    def search(self, request):
        self.auth.append(request.headers.get("Authorization", ""))
        return Response(200, json={"collection": []})


@pytest.fixture(autouse=True)
def isolated_keys(tmp_path, monkeypatch):
    """Never read or write the real credential store or key env vars during tests."""
    from biogrounder import credentials

    monkeypatch.setattr(credentials, "KEY_FILE", tmp_path / "keys.json")
    monkeypatch.setattr(credentials, "_keyring", lambda: None)
    for var in ("BIOPORTAL_API_KEY", "NCBI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path / "keys.json"


@pytest.fixture
def knowledge_dir(tmp_path, monkeypatch) -> Path:
    dest = tmp_path / "knowledge"
    shutil.copytree(REPO / "knowledge", dest, ignore=shutil.ignore_patterns("runs"))
    src = (dest / "sources.yaml").read_text(encoding="utf-8")  # don't wait seconds between fake polls
    (dest / "sources.yaml").write_text(src.replace("poll_seconds: 5", "poll_seconds: 0.01"), encoding="utf-8")
    cfg = (dest / "config.yaml").read_text(encoding="utf-8")  # one more model call: on only in the tests of it
    assert "check_unnamed_terms: true" in cfg
    (dest / "config.yaml").write_text(
        cfg.replace("check_unnamed_terms: true", "check_unnamed_terms: false"), encoding="utf-8"
    )
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(dest))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("BIOGROUNDER_BRAIN", "client")
    monkeypatch.setenv("BIOGROUNDER_ALLOWED_HOSTS", "testserver,localhost,localhost:*")  # TestClient's host
    return dest


@pytest.fixture
def fake_services():
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/search.*").mock(side_effect=ols_search)
        router.get(
            url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/ontologies/[a-z]+/terms/[^?]+/hierarchical(Ancestors|Parents).*"
        ).mock(side_effect=ols_hierarchy)
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/(ontologies/[a-z]+/)?terms.*").mock(
            side_effect=ols_term
        )
        router.get(url__regex=r"https://mygene\.info/v3/query.*").mock(side_effect=mygene)
        router.get(url__regex=r"https://mygene\.info/v3/gene/.*").mock(side_effect=mygene_by_id)
        router.get(url__regex=r"https://api\.ncbi\.nlm\.nih\.gov/datasets/v2/gene/id/.*").mock(
            side_effect=ncbi_orthologs
        )
        router.get(url__regex=r"https://rest\.uniprot\.org/uniprotkb/search.*").mock(
            return_value=Response(200, json={"results": []})
        )
        router.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(side_effect=mydisease)
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/search.*").mock(side_effect=monarch)
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/entity/.*").mock(
            side_effect=monarch_entity
        )
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/semsim/compare/.*").mock(
            side_effect=monarch_semsim_compare
        )
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/association.*").mock(
            side_effect=monarch_association
        )
        router.post(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/semsim/search").mock(
            side_effect=monarch_semsim_search
        )
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/QuickGO/services/annotation/search.*").mock(
            side_effect=quickgo
        )
        router.get(url__regex=r"https://github\.com/monarch-initiative/maxo-annotations/.*").mock(
            return_value=Response(200, text=MAXO_TSV)
        )
        router.get(url__regex=r"https://github\.com/monarch-initiative/dismech/.*").mock(
            return_value=Response(200, text=DISMECH_TSV)
        )
        router.get(url__regex=r"https://raw\.githubusercontent\.com/monarch-initiative/namo/.*").mock(
            return_value=Response(200, text=NAMO_YAML)
        )
        router.get(url__regex=r"https://mychem\.info/v1/query.*").mock(side_effect=mychem)
        router.get(url__regex=r"https://reactome\.org/ContentService/search/query.*").mock(side_effect=reactome_search)
        router.get(url__regex=r"https://reactome\.org/ContentService/data/query/.*").mock(side_effect=reactome_get)
        router.get(url__regex=r"https://eutils\.ncbi\.nlm\.nih\.gov/entrez/eutils/.*").mock(side_effect=eutils)
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/entity/autocomplete/.*").mock(
            side_effect=pubtator
        )
        router.get(url__regex=r"https://myvariant\.info/v1/query.*").mock(side_effect=myvariant)
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/relations.*").mock(
            side_effect=pubtator_relations
        )
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/search/.*").mock(
            side_effect=pubtator_search
        )
        pt = PubTatorText()
        router.post(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/request\.cgi").mock(
            side_effect=pt.request
        )
        router.post(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/retrieve\.cgi").mock(
            side_effect=pt.retrieve
        )
        router.pubtator_text = pt
        RELATION_CALLS.clear()
        router.relation_calls = RELATION_CALLS
        bp = BioPortal()
        router.post(url__regex=r"https://data\.bioontology\.org/annotator.*").mock(side_effect=bp.annotator)
        router.get(url__regex=r"https://data\.bioontology\.org/search.*").mock(side_effect=bp.search)
        router.bioportal = bp
        yield router


class FakeAnthropic:
    """Answers Messages API calls with queued JSON payloads, and records the request bodies."""

    def __init__(self, answers: list[dict]):
        self.answers = list(answers)
        self.requests: list[dict] = []

    def handler(self, request):
        import httpx2

        self.requests.append(json.loads(request.content))
        payload = self.answers.pop(0)
        return httpx2.Response(
            200,
            json={
                "id": f"msg_{len(self.requests)}",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 10},
            },
        )

    def client(self):
        import anthropic
        import httpx2

        return anthropic.AsyncAnthropic(
            api_key="test-key",
            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self.handler)),
        )


@pytest.fixture
def missed_listed_only(knowledge_dir):
    """For a test about something else: a term an annotator found and the run lacks is listed, not a reason for
    review (the fake BioPortal finds 'DMD' in any text)."""
    with (knowledge_dir / "config.yaml").open("a", encoding="utf-8") as f:
        f.write("\nreview_possibly_missed: false\n")
    return knowledge_dir
