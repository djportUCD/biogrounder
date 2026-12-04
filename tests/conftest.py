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
        "xrefs": ["DOID:11723", "MESH:D020388", "OMIM:310200", "Orphanet:98896", "ICD10CM:G71.01",
                  "UMLS:C0013264", "SCTID:76670001", "NCIT:C75489"],
    },
    "MONDO:1010199": {
        "label": "muscular dystrophy, Duchenne type, non-human animal",
        "onto": "mondo",
        "syn": [],
        "desc": "Duchenne type in non-human animals.",
        "xrefs": [],
    },
    "DOID:11723": {"label": "Duchenne muscular dystrophy", "onto": "doid", "syn": [], "desc": "A muscular dystrophy.", "xrefs": []},
    "GO:0042383": {"label": "sarcolemma", "onto": "go", "syn": [], "desc": "The outer membrane of a muscle cell.", "xrefs": []},
    "HP:0001324": {"label": "Muscle weakness", "onto": "hp", "syn": ["Muscular weakness"], "desc": "Reduced strength.", "xrefs": []},
    "MP:0001261": {"label": "obese", "onto": "mp", "syn": ["obesity"], "desc": "Excess body fat.", "xrefs": []},
    "HP:0001513": {"label": "Obesity", "onto": "hp", "syn": [], "desc": "Excess body fat.", "xrefs": []},
    "HP:0003701": {"label": "Proximal muscle weakness", "onto": "hp", "syn": [], "desc": "Weakness of proximal muscles.", "xrefs": []},
    "HP:0003202": {"label": "Skeletal muscle atrophy", "onto": "hp", "syn": [], "desc": "Muscle wasting.", "xrefs": []},
    "HP:0003011": {"label": "Abnormality of the musculature", "onto": "hp", "syn": [], "desc": "", "xrefs": []},
    # An obsolete term with an official replacement, as OLS reports it.
    "GO:0005636": {"label": "obsolete sarcolemma membrane", "onto": "go", "syn": [], "desc": "", "xrefs": [],
                   "obsolete": True, "replaced_by": "http://purl.obolibrary.org/obo/GO_0042383"},
}

# is_a parents, for near-miss scoring (OLS hierarchicalParents / hierarchicalAncestors).
PARENTS = {
    "HP:0003701": ["HP:0001324"],
    "HP:0001324": ["HP:0003011"],
    "HP:0003202": ["HP:0003011"],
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
                    "annotation": {"database_cross_reference": t["xrefs"]},
                    "obo_xref": [],
                    "is_obsolete": t.get("obsolete", False),
                    "term_replaced_by": t.get("replaced_by"),
                    "is_defining_ontology": True,
                    "iri": f"http://purl.obolibrary.org/obo/{curie.replace(':', '_')}",
                }
            ]
        }
    }


def ols_search(request):
    q = request.url.params.get("q", "").lower()
    allowed = set(request.url.params.get("ontology", "").split(","))
    ids = [c for c in SEARCH.get(q, []) if TERMS[c]["onto"] in allowed]
    return Response(200, json={"response": {"docs": [_doc(c) for c in ids], "numFound": len(ids)}})


def ols_hierarchy(request):
    from urllib.parse import unquote

    path = request.url.raw_path.decode()
    iri = unquote(unquote(path.split("/terms/")[1].split("/")[0]))
    curie = iri.rsplit("/", 1)[-1].replace("_", ":", 1)
    ids = PARENTS.get(curie, []) if path.split("?")[0].endswith("hierarchicalParents") else _ancestors(curie)
    return Response(200, json={"_embedded": {"terms": [{"obo_id": c, "label": TERMS.get(c, {}).get("label", "")} for c in ids]},
                               "page": {"size": 200, "totalElements": len(ids), "totalPages": 1, "number": 0}})


def ols_term(request):
    curie = request.url.params.get("obo_id", "")
    if curie not in TERMS:
        return Response(200, json={"page": {"totalElements": 0}})
    return Response(200, json=_term_payload(curie))


def mygene(request):
    q = request.url.params.get("q", "")
    if "DMD" in q.upper() or "HGNC:2928" in q or "ENSG00000198947" in q:
        hits = [{"_id": "1756", "entrezgene": "1756", "symbol": "DMD", "name": "dystrophin", "taxid": 9606, "HGNC": "2928"}]
    else:
        hits = []
    return Response(200, json={"hits": hits})


def mygene_by_id(request):
    if request.url.path.endswith("/1756"):
        return Response(200, json={"_id": "1756", "entrezgene": "1756", "symbol": "DMD", "name": "dystrophin", "taxid": 9606, "HGNC": "2928"})
    return Response(404, json={"success": False})


# ---------------------------------------------------------------- miniature outside services
def mydisease(request):
    q = request.url.params.get("q", "").lower()
    dmd = {"_id": "MONDO:0010679", "mondo": {"mondo": "MONDO:0010679", "label": "Duchenne muscular dystrophy",
                                              "xrefs": {"doid": ["DOID:11723"], "mesh": ["D020388"]}}}
    hits = [dmd] if ("duchenne" in q or "d020388" in q or q.endswith("omim:310200")
                     or q.endswith("icd10cm:g71")) else []  # G71.01 itself is not listed: the parent is
    return Response(200, json={"hits": hits})


def monarch(request):
    q = request.url.params.get("q", "").lower()
    items = []
    if "duchenne" in q:
        items = [{"id": "MONDO:0010679", "name": "Duchenne muscular dystrophy", "synonym": ["DMD"], "xref": ["DOID:11723"]}]
    if "muscle weakness" in q:  # a zebrafish phenotype: not an ontology the phenotype kind allows
        items = [{"id": "ZP:0001511", "name": "muscle decreased strength, abnormal", "synonym": ["muscle weakness"]}]
    return Response(200, json={"items": items})


MONARCH_ENTITIES = {  # shaped like api-v3.monarchinitiative.org/v3/api/entity/{id}
    "MONDO:0010679": {
        "id": "MONDO:0010679", "name": "Duchenne muscular dystrophy",
        "xref": ["DOID:11723", "NANDO:1200488", "OMIM:310200", "Orphanet:98896", "UMLS:C0013264"],
        "mappings": [{"id": "SCTID:76670001", "url": "x"}, {"id": "NCIT:C75482", "url": "x"}],
        "causal_gene": [{"id": "HGNC:2928", "name": "DMD", "category": "biolink:Gene"}],
        "causes_disease": None,
    },
    "HGNC:2928": {
        "id": "HGNC:2928", "name": "DMD", "xref": ["ENSEMBL:ENSG00000198947", "OMIM:300377"],
        "mappings": [{"id": "NCBIGene:1756", "url": "x"}, {"id": "UniProtKB:P11532", "url": "x"}],
        "causes_disease": [{"id": "MONDO:0010679", "name": "Duchenne muscular dystrophy"},
                           {"id": "MONDO:0010311", "name": "Becker muscular dystrophy"}],
        "causal_gene": None,
    },
}


def monarch_entity(request):
    rec = MONARCH_ENTITIES.get(request.url.path.rsplit("/", 1)[-1])
    return Response(200, json=rec) if rec else Response(404, json={"detail": "not found"})


def mychem(request):
    if 'chebi.id:"CHEBI:15365"' in request.url.params.get("q", ""):  # aspirin: MeSH lives in other sources
        return Response(200, json={"hits": [{"umls": {"mesh": "D001241"}, "pharmgkb": {"xrefs": {"mesh": "D001241"}}}]})
    if "60-18-4" in request.url.params.get("q", ""):
        return Response(200, json={"hits": [{"chebi": [{"id": "CHEBI:17895", "name": "L-tyrosine"},
                                                       {"id": "CHEBI:58315", "name": "L-tyrosine zwitterion"}],
                                             "pubchem": {"cid": 6057}}]})
    return Response(200, json={"hits": []})


def reactome_search(request):
    q = request.url.params.get("query", "").lower()
    entries = []
    if "thyroid" in q:
        entries = [{"stId": "R-HSA-209968", "name": "<span class=\"highlighting\">Thyroxine</span> biosynthesis",
                    "summation": "Thyroid hormones are made by iodination of tyrosines."}]
    return Response(200, json={"results": [{"entries": entries}]})


def reactome_get(request):
    if request.url.path.endswith("/R-HSA-209968"):
        return Response(200, json={"stId": "R-HSA-209968", "displayName": "Thyroxine biosynthesis", "name": ["Thyroxine biosynthesis"]})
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
        for i in ids if i == "9913"
    )
    return Response(200, text=f"<?xml version='1.0'?><TaxaSet>{taxa}</TaxaSet>")


def pubtator(request):
    q, concept = request.url.params.get("query", "").lower(), request.url.params.get("concept")
    if concept == "DISEASE" and "duchenne" in q:
        return Response(200, json=[{"_id": "@DISEASE_Muscular_Dystrophy_Duchenne", "db": "ncbi_mesh", "db_id": "D020388",
                                    "name": "Muscular Dystrophy, Duchenne"}])
    if concept == "GENE" and q == "dmd":
        return Response(200, json=[{"_id": "@GENE_DMD", "db": "ncbi_gene", "db_id": "1756", "name": "DMD"}])
    if concept == "GENE" and q == "lep":  # like the real service: the symbol entity shows the mouse Gene ID
        return Response(200, json=[{"_id": "@GENE_LEP", "db": "ncbi_gene", "db_id": "16846", "name": "Lep"},
                                   {"_id": "@GENE_LEPR", "db": "ncbi_gene", "db_id": "24536", "name": "Lepr"}])
    if concept == "DISEASE" and q == "obesity":
        return Response(200, json=[{"_id": "@DISEASE_Obesity", "db": "ncbi_mesh", "db_id": "D009765", "name": "Obesity"}])
    if concept == "CHEMICAL" and q == "metformin":
        return Response(200, json=[{"_id": "@CHEMICAL_Metformin", "db": "ncbi_mesh", "db_id": "D008687", "name": "Metformin"}])
    if concept == "CHEMICAL" and q == "acetylsalicylic acid":  # several matches, no exact name: only MeSH can tell
        return Response(200, json=[{"_id": "@CHEMICAL_Aspirin", "db": "ncbi_mesh", "db_id": "D001241", "name": "Aspirin",
                                    "match": "Multiple matches"}])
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
        lines = ["00000|t|x", "00000|a|-NoAbstract-",
                 tab.join(["00000", "0", "3", "DMD", "Gene", "1756"]),
                 tab.join(["00000", "10", "37", "Duchenne muscular dystrophy", "Disease", "MESH:D020388"]),
                 tab.join(["00000", "45", "56", "rs123456789", "SNP", "rs123456789"])]
        return Response(200, text=nl.join(lines) + nl)


def myvariant(request):
    q = request.url.params.get("q", "")
    if "rs113993960" in q:
        return Response(200, json={"hits": [{"_id": "chr7:g.117199646_117199648del", "dbsnp": {"rsid": "rs113993960", "gene": [{"symbol": "CFTR"}]},
                                             "clinvar": {"rcv": [{"conditions": {"name": "Cystic fibrosis"}, "clinical_significance": "Pathogenic"}]}}]})
    return Response(200, json={"hits": []})


RELATION_CALLS: list[tuple] = []


def pubtator_relations(request):
    e1, e2 = request.url.params.get("e1"), request.url.params.get("e2")
    RELATION_CALLS.append((e1, e2, request.url.params.get("type")))
    lep, obesity, metformin = "@GENE_LEP", "@DISEASE_Obesity", "@CHEMICAL_Metformin"
    if {e1, e2} == {lep, obesity}:  # gene-disease rows run disease -> gene; 'associate' comes back both ways
        return Response(200, json=[
            {"type": "associate", "source": obesity, "target": lep, "publications": 5000},
            {"type": "associate", "source": lep, "target": obesity, "publications": 30},
            {"type": "stimulate", "source": obesity, "target": lep, "publications": 2},
        ])
    if {e1, e2} == {metformin, obesity}:
        return Response(200, json=[{"type": "treat", "source": metformin, "target": obesity, "publications": 300}])
    if e1 == "@DISEASE_Muscular_Dystrophy_Duchenne" and e2 == "gene":  # all of a disease's gene neighbours
        return Response(200, json=[
            {"type": "associate", "source": e1, "target": "@GENE_DMD", "publications": 2977},
            {"type": "inhibit", "source": e1, "target": "@GENE_DMD", "publications": 642},
            {"type": "associate", "source": "@GENE_DMD", "target": e1, "publications": 10},
            {"type": "associate", "source": e1, "target": "@GENE_UTRN", "publications": 1},
        ])
    if {e1, e2} == {"@GENE_DMD", "@DISEASE_Muscular_Dystrophy_Duchenne"}:
        return Response(200, json=[{"type": "cause", "source": "@GENE_DMD", "target": "@DISEASE_Muscular_Dystrophy_Duchenne", "publications": 812}])
    return Response(200, json=[])


def pubtator_search(request):  # the journal echoes the query, so tests can see what was asked
    return Response(200, json={"count": 812, "results": [{"pmid": 1, "title": "Dystrophin and DMD",
                                                          "journal": request.url.params.get("text"), "date": "1990-01-01"}]})


class BioPortal:
    """Records the Authorization header so tests can check the key is sent (and only there)."""

    def __init__(self):
        self.auth: list[str] = []

    def annotator(self, request):
        self.auth.append(request.headers.get("Authorization", ""))
        return Response(200, json=[{
            "annotatedClass": {"@id": "http://purl.obolibrary.org/obo/MONDO_0010679", "prefLabel": "Duchenne muscular dystrophy"},
            "annotations": [{"from": 10, "to": 35, "text": "DUCHENNE MUSCULAR DYSTROPHY"}],
        }])

    def search(self, request):
        self.auth.append(request.headers.get("Authorization", ""))
        return Response(200, json={"collection": []})


@pytest.fixture(autouse=True)
def isolated_keys(tmp_path, monkeypatch):
    """Never read or write the real credential store or key env vars during tests."""
    from description_to_ontology_plus_mcp import credentials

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
    monkeypatch.setenv("DESCRIPTION_TO_ONTOLOGY_KNOWLEDGE_DIR", str(dest))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("DESCRIPTION_TO_ONTOLOGY_BRAIN", "client")
    return dest


@pytest.fixture
def fake_services():
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/search.*").mock(side_effect=ols_search)
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/ontologies/[a-z]+/terms/[^?]+/hierarchical(Ancestors|Parents).*").mock(
            side_effect=ols_hierarchy)
        router.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/(ontologies/[a-z]+/)?terms.*").mock(side_effect=ols_term)
        router.get(url__regex=r"https://mygene\.info/v3/query.*").mock(side_effect=mygene)
        router.get(url__regex=r"https://mygene\.info/v3/gene/.*").mock(side_effect=mygene_by_id)
        router.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(side_effect=mydisease)
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/search.*").mock(side_effect=monarch)
        router.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/entity/.*").mock(side_effect=monarch_entity)
        router.get(url__regex=r"https://mychem\.info/v1/query.*").mock(side_effect=mychem)
        router.get(url__regex=r"https://reactome\.org/ContentService/search/query.*").mock(side_effect=reactome_search)
        router.get(url__regex=r"https://reactome\.org/ContentService/data/query/.*").mock(side_effect=reactome_get)
        router.get(url__regex=r"https://eutils\.ncbi\.nlm\.nih\.gov/entrez/eutils/.*").mock(side_effect=eutils)
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/entity/autocomplete/.*").mock(side_effect=pubtator)
        router.get(url__regex=r"https://myvariant\.info/v1/query.*").mock(side_effect=myvariant)
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/relations.*").mock(side_effect=pubtator_relations)
        router.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/search/.*").mock(side_effect=pubtator_search)
        pt = PubTatorText()
        router.post(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/request\.cgi").mock(side_effect=pt.request)
        router.post(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/retrieve\.cgi").mock(side_effect=pt.retrieve)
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
