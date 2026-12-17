"""Abbreviations a text spells out, diseases named after their gene, and MONDO's animal diseases."""

from __future__ import annotations

from urllib.parse import unquote

import pytest
from httpx import Response

from biogrounder.config import Settings
from biogrounder.grounding import Grounder
from biogrounder.longforms import long_forms, spelled_out
from biogrounder.models import Mention
from biogrounder.pipeline import Engine

from . import conftest
from .conftest import FakeAnthropic
from .test_core import make_engine, run

ANIMAL = "MONDO:0005583"


def term(label: str, *syn: str, onto: str = "mondo") -> dict:
    return {"label": label, "onto": onto, "syn": list(syn), "desc": "", "xrefs": []}


TERMS = {
    "MONDO:0008383": term("rheumatoid arthritis"),
    "MONDO:0019403": term("refractory anemia", "RA"),
    "MONDO:0005027": term("epilepsy"),
    "MONDO:0014633": term("epilepsy with myoclonic atonic seizures"),
    "MONDO:0015802": term("autosomal dominant non-syndromic intellectual disability"),
    "MONDO:0005021": term("dilated cardiomyopathy"),
    "MONDO:0007269": term("dilated cardiomyopathy 1A"),
    "MONDO:0008310": term("Hutchinson-Gilford progeria syndrome"),
    "MONDO:0030693": term("immunodeficiency 96"),
    "MONDO:7770375": term("dilated cardiomyopathy, LMNA-related, dog"),
    "MONDO:1000001": term("infectious peritonitis, domestic cat", "feline infectious peritonitis"),
    "MONDO:0005015": term("diabetes mellitus", "diabetes"),
    "MONDO:0015967": term("monogenic diabetes"),
    "MONDO:0010894": term("maturity-onset diabetes of the young type 3"),
    "MONDO:0005071": term("neuropathy"),
    "MONDO:0009726": term("severe early-onset axonal neuropathy due to MFN2 deficiency"),
    "MONDO:0011003": term("neuropathy type 6A"),
    "MONDO:0002545": term("spinal cord disease", "myelopathy"),
    "MONDO:1000002": term("inherited degenerative myelopathy, dog"),
    "MONDO:0010526": term("Fabry disease", "alpha-galactosidase A deficiency"),
    "MONDO:0007450": term("neurohypophyseal diabetes insipidus", "GLA deficiency of the pituitary"),
    "MONDO:0007739": term("Huntington disease"),
    "MONDO:0016621": term("juvenile Huntington disease"),
    "MONDO:0005010": term("coronary artery disease", "CAD"),
    "MONDO:0014647": term("developmental and epileptic encephalopathy, 50"),
    "MONDO:0100001": term("LMNA-related disorder"),
    "MONDO:7770445": term("dilated cardiomyopathy, LMNA-related, macaque"),
    "GO:0002138": term("retinoic acid biosynthetic process", "retinoic acid biosynthesis", onto="go"),
}
PARENTS = {
    "MONDO:0014633": ["MONDO:0005027"],
    "MONDO:0007269": ["MONDO:0005021"],
    "MONDO:7770375": ["MONDO:1010448"],
    "MONDO:1010448": [ANIMAL],
    "MONDO:1000001": [ANIMAL],
    "MONDO:1010199": [ANIMAL],
    "MONDO:1000002": [ANIMAL],
    "MONDO:7770445": [ANIMAL],
    "MONDO:0016621": ["MONDO:0007739"],
    "MONDO:0015967": ["MONDO:0005015"],
    "MONDO:0010894": ["MONDO:0015967"],
    "MONDO:0011003": ["MONDO:0005071"],
    "MONDO:0009726": ["MONDO:0011003"],
}
SEARCH = {
    "ra": ["MONDO:0019403"],
    "rheumatoid arthritis": ["MONDO:0008383"],
    "ra biosynthesis": [],
    "retinoic acid biosynthesis": ["GO:0002138"],
    "epilepsy": ["MONDO:0005027"],
    "slc6a1-related epilepsy": [],
    "lmna-related dilated cardiomyopathy": ["MONDO:7770375", "MONDO:7770445"],
    "lmna-related disorder": ["MONDO:0100001"],
    "huntington disease": ["MONDO:0007739"],
    "cad patients": ["MONDO:0005010"],
    "dilated cardiomyopathy": ["MONDO:0005021"],
    "diabetes": ["MONDO:0005015"],
    "neuropathy": ["MONDO:0005071"],
    "myelopathy": ["MONDO:0002545"],
    "inherited degenerative myelopathy": ["MONDO:1000002"],
    "gla deficiency": ["MONDO:0007450", "MONDO:0010526"],
    "infectious peritonitis": ["MONDO:1000001"],
    "duchenne muscular dystrophy": ["MONDO:1010199", "MONDO:0010679"],
}
GENES = {
    "SLC6A1": ("HGNC:11042", 6529, ["MONDO:0014633", "MONDO:0015802"]),
    "LMNA": ("HGNC:6636", 4000, ["MONDO:0008310", "MONDO:0005021", "MONDO:0007269"]),
    "HNF1A": ("HGNC:11621", 6927, ["MONDO:0015967", "MONDO:0010894"]),
    "MFN2": ("HGNC:16877", 9927, ["MONDO:0011003", "MONDO:0009726"]),
    "GLA": ("HGNC:4296", 2717, ["MONDO:0010526"]),
    "HTT": ("HGNC:4851", 3064, ["MONDO:0016621", "MONDO:0007739"]),
    "CAD": ("HGNC:1424", 790, ["MONDO:0014647"]),
    "NEW1": ("HGNC:99999", 99999, ["MONDO:0030693"]),
    "LIG1": ("HGNC:6598", 3978, ["MONDO:0030693"]),
}


# The genes Monarch records as causing a disease: one for Huntington disease, several for the group.
CAUSED_BY = {"MONDO:0007739": ["HGNC:4851"], "MONDO:0005021": ["HGNC:6636", "HGNC:12403"]}


def mygene(request) -> Response:
    q = request.url.params["q"]
    hits = [
        {"entrezgene": str(n), "symbol": s, "taxid": 9606, "name": f"gene {s}", "HGNC": h.removeprefix("HGNC:")}
        for s, (h, n, _) in GENES.items()
        if f'"{s}"' in q or (s == "NEW1" and '"OLD1"' in q)  # MyGene answering with a gene of another symbol
    ]
    return Response(200, json={"hits": hits})


def entity(request) -> Response:
    for s, (h, _, diseases) in GENES.items():
        if request.url.path.endswith(h):
            causes = [{"id": d, "name": TERMS[d]["label"]} for d in diseases]
            return Response(200, json={"id": h, "name": s, "causes_disease": causes})
    for disease, genes in CAUSED_BY.items():
        if unquote(request.url.path).endswith(disease):
            return Response(200, json={"id": disease, "causal_gene": [{"id": g, "name": "a gene"} for g in genes]})
    return Response(404)


MYGENE = r"https://mygene\.info/v3/query.*"
ENTITY = r"https://api-v3\.monarchinitiative\.org/v3/api/entity/.*"


@pytest.fixture
def databases(knowledge_dir, fake_services, monkeypatch):
    for mine, theirs in ((TERMS, conftest.TERMS), (PARENTS, conftest.PARENTS), (SEARCH, conftest.SEARCH)):
        for k, v in mine.items():
            monkeypatch.setitem(theirs, k, v)
    fake_services.get(url__regex=MYGENE).mock(side_effect=mygene)
    fake_services.get(url__regex=ENTITY).mock(side_effect=entity)
    return fake_services


def ground(said: str, kind: str = "disease", text: str = "", query: str = ""):
    async def go():
        engine = Engine(Settings())
        try:
            mention = Mention(text=said, kind=kind, query=query or said)
            return (await engine.grounder.ground_many([mention], text=text))[0]
        finally:
            await engine.aclose()

    return run(go())


def labels(g) -> list[str]:
    return [c.label for c in g.candidates]


# ------------------------------------------------------------------ abbreviations a text spells out
@pytest.mark.parametrize(
    ("text", "short", "long"),
    [
        ("Rheumatoid arthritis (RA) is common.", "RA", "Rheumatoid arthritis"),
        ("We studied RA (rheumatoid arthritis) in mice.", "RA", "rheumatoid arthritis"),
        ("thymic stromal lymphopoietin (TSLP)", "TSLP", "thymic stromal lymphopoietin"),
        ("the PTEN induced putative kinase 1 (PINK1) gene", "PINK1", "PTEN induced putative kinase 1"),
        ("cells made cyclooxygenase-2 (COX2)", "COX2", "cyclooxygenase-2"),
        ("and transforming growth factor \u03b2 (TGF-\u03b2)", "TGF-\u03b2", "transforming growth factor \u03b2"),
        ("experimental autoimmune encephalomyelitis (EAE)", "EAE", "experimental autoimmune encephalomyelitis"),
        ("loss of the corpus luteum (CL; n = 5)", "CL", "corpus luteum"),
        ("mesenchymal stem cells (MSCs) grew", "MSC", "mesenchymal stem cells"),
        ("pulmonary tuberculosis (TB)", "TB", "tuberculosis"),
    ],
)
def test_what_a_text_says_a_short_form_stands_for(text, short, long):
    assert long_forms(text)[short] == long


@pytest.mark.parametrize(
    "text",
    [
        "Mice (n = 5) were used (P50) on day 3 (Fig1).",
        "Rheumatoid arthritis (RA) and retinoic acid (RA) were compared.",  # two meanings: neither
        "the K(ATP) channel",
        "in the assay (IA)",
        "Rheumatoid arthritis RA",
        "(RA)",
        "()( (RA)) ((",
        "",
    ],
)
def test_what_is_no_definition(text):
    assert long_forms(text) == {}


def test_a_phrase_is_spelled_out():
    known = {"RA": "retinoic acid", "MSC": "mesenchymal stem cells", "A": "x\\1"}
    assert spelled_out("RA biosynthesis", known) == "retinoic acid biosynthesis"
    assert spelled_out("MSCs", known) == "mesenchymal stem cells"
    assert spelled_out("RAB5", known) == spelled_out("RA-17", known) == spelled_out("ra", known) == ""
    assert spelled_out("A", known) == "x\\1"


def test_a_long_form_takes_no_search_away():
    known = {"CD31": "Cluster of differentiation 31", "RA": "rheumatoid arthritis"}
    gene = Mention(text="CD31", kind="gene", query="CD31", alt_queries=["PECAM1"])
    assert Grounder._with_long_form(gene, known).alt_queries == ["PECAM1", "Cluster of differentiation 31"]
    assert Grounder._with_long_form(Mention(text="RA", kind="disease", query="RA"), known).alt_queries == [
        "rheumatoid arthritis"
    ]
    said = Mention(text="RA patients", kind="disease", query="rheumatoid arthritis")  # already spelled out
    assert Grounder._with_long_form(said, known) is said


def test_the_texts_own_long_form_is_searched_too(databases):
    text = "Patients with rheumatoid arthritis (RA) were seen. RA was severe."
    assert labels(ground("RA"))[0] == "refractory anemia"
    g = ground("RA", text=text)
    assert labels(g) == ["rheumatoid arthritis", "refractory anemia"]
    made = ground("RA biosynthesis", "biological_process", "Retinoic acid (RA) forms. RA biosynthesis needs it.")
    assert labels(made)[0] == "retinoic acid biosynthetic process"


# ------------------------------------------------------------------ diseases named after their gene
def test_a_disease_named_after_its_gene(databases):
    g = ground("SLC6A1-related epilepsy")
    assert labels(g) == ["epilepsy with myoclonic atonic seizures", "epilepsy"]  # not the disability: no epilepsy
    assert g.candidates[0].by_gene == "SLC6A1" and not g.candidates[1].by_gene
    assert "monarch" in g.candidates[0].source


def test_when_the_name_says_no_kind_only_a_genes_single_disease_is_offered(databases):
    assert labels(ground("LIG1 syndrome")) == ["immunodeficiency 96"]
    assert labels(ground("LMNA syndrome")) == []
    assert labels(ground("LIG1 inhibitor toxicity")) == []


def test_of_a_genes_diseases_the_specific_one_comes_first(databases):
    assert labels(ground("HNF1A diabetes"))[:2] == [
        "maturity-onset diabetes of the young type 3",
        "monogenic diabetes",
    ]
    assert labels(ground("MFN2 neuropathy"))[0] == "severe early-onset axonal neuropathy due to MFN2 deficiency"


def test_a_genes_only_disease_goes_above_what_no_name_fits(databases):
    g = ground("GLA deficiency")
    assert labels(g)[:2] == ["Fabry disease", "neurohypophyseal diabetes insipidus"]
    assert g.candidates[0].by_gene == "GLA"


def test_the_disease_the_phrase_names_stays_above_its_own_subtypes(databases):
    g = ground("HTT-related Huntington disease")
    assert labels(g)[:2] == ["Huntington disease", "juvenile Huntington disease"]
    assert g.candidates[0].by_gene == "HTT" and g.candidates[0].matched_as


def test_a_group_many_genes_cause_stays_below_this_genes_own_kind_of_it(databases):
    g = ground("LMNA-related dilated cardiomyopathy")
    assert labels(g)[:2] == ["dilated cardiomyopathy 1A", "dilated cardiomyopathy"]
    assert [c.by_gene for c in g.candidates[:2]] == ["LMNA", "LMNA"]


def test_an_abbreviation_that_is_also_a_gene_does_not_outrank_what_was_found(databases):
    g = ground("CAD patients")
    assert labels(g) == ["coronary artery disease", "developmental and epileptic encephalopathy, 50"]
    assert g.candidates[1].by_gene == "CAD"


def test_a_named_disease_is_not_looked_up_through_its_gene(databases):
    route = databases.get(url__regex=ENTITY).mock(side_effect=entity)
    before = route.call_count
    assert labels(ground("LMNA-related disorder")) == ["LMNA-related disorder"]
    assert labels(ground("OLD1 syndrome")) == []  # the gene found is not called OLD1
    assert labels(ground("LIG1 syndrome", kind="phenotype")) == []
    assert route.call_count == before


def test_the_gene_it_was_found_through_is_kept_with_the_answer(databases):
    reading = {
        "summary": "",
        "function": "",
        "mechanism": "",
        "why": "",
        "mentions": [
            {
                "text": "SLC6A1-related epilepsy",
                "kind": "disease",
                "query": "SLC6A1-related epilepsy",
                "alt_queries": [],
                "evidence": "SLC6A1-related epilepsy",
                "implied": False,
            }
        ],
        "relations": [],
    }
    choice = {
        "decisions": [
            {"mention_index": 0, "curie": "MONDO:0014633", "match_type": "exact", "confidence": 0.9, "rationale": "ok"}
        ],
        "notes": "",
    }

    async def go():
        engine = make_engine(FakeAnthropic([reading, choice]))
        try:
            return await engine.analyze("A child with SLC6A1-related epilepsy.")
        finally:
            await engine.aclose()

    [ann] = run(go()).annotations
    assert ann.curie == "MONDO:0014633" and "SLC6A1" in ann.rationale and "Monarch" in ann.rationale


def test_a_word_that_is_no_gene_asks_monarch_nothing(databases):
    route = databases.get(url__regex=ENTITY).mock(side_effect=entity)
    before = route.call_count
    ground("HIV-related epilepsy")
    ground("epilepsy")
    assert route.call_count == before


def test_monarch_being_down_is_said_and_stops_nothing(databases):
    databases.get(url__regex=ENTITY).mock(return_value=Response(500))
    g = ground("SLC6A1-related epilepsy")
    assert labels(g) == ["epilepsy"]
    assert any("SLC6A1" in n for n in g.helper_notes)
    assert any(source == "monarch" for source, _, _ in g._failed)


# ------------------------------------------------------------------ MONDO's animal diseases
def test_an_animals_disease_goes_below_the_human_one(databases):
    assert labels(ground("LMNA-related dilated cardiomyopathy")) == [
        "dilated cardiomyopathy 1A",
        "dilated cardiomyopathy",
        "dilated cardiomyopathy, LMNA-related, dog",
        "dilated cardiomyopathy, LMNA-related, macaque",
    ]
    mice = labels(ground("LMNA-related dilated cardiomyopathy", text="Lmna mutant mice were studied."))
    assert mice[0] == "dilated cardiomyopathy 1A" and mice[-1].endswith("macaque")
    assert labels(ground("Duchenne muscular dystrophy", text="the mdx mouse"))[0] == "Duchenne muscular dystrophy"


def test_it_stays_first_when_the_text_is_about_that_animal(databases):
    g = ground("LMNA-related dilated cardiomyopathy", text="Two dogs had LMNA-related dilated cardiomyopathy.")
    assert labels(g)[0] == "dilated cardiomyopathy, LMNA-related, dog"


@pytest.mark.parametrize(
    "text",
    [
        "Biopsies of patients with LMNA-related dilated cardiomyopathy were stained for DOG-1.",
        "Patients with LMNA-related dilated cardiomyopathy; hot dog intake was recorded.",
    ],
)
def test_a_word_in_a_text_about_people_does_not_bring_the_animal_first(databases, text):
    assert labels(ground("LMNA-related dilated cardiomyopathy", text=text))[0] == "dilated cardiomyopathy 1A"


def test_an_animal_named_in_the_text_is_left_where_the_search_put_it(databases):
    phrase = "LMNA-related dilated cardiomyopathy"
    plain = {c.label: c.score for c in ground(phrase).candidates}
    macaques = {c.label: c.score for c in ground(phrase, text="Rhesus macaques were studied.").candidates}
    people = {c.label: c.score for c in ground(phrase, text="Patients, some of whom kept a dog.").candidates}
    dog, macaque = "dilated cardiomyopathy, LMNA-related, dog", "dilated cardiomyopathy, LMNA-related, macaque"
    assert people[dog] >= plain[dog]  # not put below: a dog is in the text
    assert max(people, key=people.get) == "dilated cardiomyopathy 1A"  # and not put first: so are people
    assert macaques[dog] == plain[dog] and macaques[macaque] >= plain[macaque]


def test_it_stays_first_when_no_human_disease_is_named(databases):
    assert labels(ground("infectious peritonitis"))[0] == "infectious peritonitis, domestic cat"


def test_it_stays_first_when_only_the_end_of_the_phrase_names_a_human_disease(databases):
    assert labels(ground("inherited degenerative myelopathy"))[0] == "inherited degenerative myelopathy, dog"


def test_what_a_person_confirmed_stays_first(databases):
    async def go():
        engine = Engine(Settings())
        try:
            await engine.learn_term(
                "LMNA-related dilated cardiomyopathy", "MONDO:7770375", "disease", status="confirmed", source="curator"
            )
            mention = Mention(
                text="LMNA-related dilated cardiomyopathy", kind="disease", query="LMNA-related dilated cardiomyopathy"
            )
            return (await engine.grounder.ground_many([mention]))[0]
        finally:
            await engine.aclose()

    assert labels(run(go()))[0] == "dilated cardiomyopathy, LMNA-related, dog"


def test_an_outage_while_checking_animals_is_said(databases):
    databases.get(
        url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/ontologies/[a-z]+/terms/[^?]+/hierarchical(Ancestors|Parents).*"
    ).mock(return_value=Response(400))
    g = ground("Duchenne muscular dystrophy")
    assert len(g.candidates) >= 2 and any("animal" in n for n in g.helper_notes)
    assert ("ols", "helper search", "SourceError") in g._failed or any(s == "ols" for s, _, _ in g._failed)
